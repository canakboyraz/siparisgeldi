"""Panel: özet, Telegram bağlama, TrendyolGo kurulum, siparişler, profil."""
import re
import json
import secrets
from calendar import monthrange
from datetime import datetime, timedelta
from flask import Blueprint, render_template, redirect, url_for, flash, request, current_app, jsonify
from flask_login import login_required, current_user
from sqlalchemy import func, or_
from sqlalchemy.exc import SQLAlchemyError
import pytz

from extensions import db
from models import (Integration, Order, ProductCost, ProductAlias, PlatformExpense, DailyAdvertisingExpense,
                    MonthlyExpense, PlatformCommission, AdisyoReport, AdisyoConnection, AppState)
from integrations import getir, hepsiburada as hb, migros, posentegra as pe, trendyol_marketplace as tmp, trendyolgo as tgo, yemeksepeti as ys
from notifications.dispatcher import send_to_user, record_whatsapp_result
from utils import DAYS_TR, DAYS_TR_SHORT, claim_refunds, day_label, day_text, money_text, parse_amount, platform_label, status_label, to_local

dashboard_bp = Blueprint("dashboard", __name__)
TURKEY_TZ = pytz.timezone("Europe/Istanbul")
TGO_FOOD_PLATFORM = "trendyolgo"
TGO_MARKET_PLATFORM = "trendyolgo_market"

PENDING_STATUSES = {"Created", "NEW_PENDING", "Pending", "New", "Scheduled", "Awaiting", "RECEIVED"}
PREPARING_STATUSES = {"Picking", "Invoiced", "Approved", "Prepared", "ScheduledApproved", "READY_FOR_PICKUP", "ACCEPTED", "PREPARED"}
DELIVERY_STATUSES = {"Shipped", "Delivery", "OnDelivery", "On_Delivery", "AtCollectionPoint", "DISPATCHED"}
CANCELLED_STATUSES = {"Cancelled", "Canceled", "CANCELED", "CANCELLED", "UnSupplied", "Rejected", "REJECTED", "AdminCancelled", "AutoCancelled"}
REFUNDED_STATUSES = {"Refunded", "Refund", "Returned", "Return", "PartiallyRefunded", "PartialRefunded", "RETURNED", "REFUNDED"}
PROBLEM_STATUSES = CANCELLED_STATUSES | REFUNDED_STATUSES
DONE_STATUSES = {"Delivered", "DELIVERED", "Completed"}
ACTIVE_EXCLUDED_STATUSES = PROBLEM_STATUSES | DONE_STATUSES
POPUP_STATUSES = PENDING_STATUSES | {"Open"}  # anlık uyarı yalnız kabul bekleyen siparişler için
UNACCEPTED_WARNING_SECONDS = 120
ORDER_POPUP_SOUND_OPTIONS = [
    ("classic", "Klasik üçlü"),
    ("double", "Çift uyarı"),
    ("short", "Kısa uyarı"),
    ("bell", "Zil tonu"),
]


def _turkey_calendar_date(value):
    """Return the Turkey calendar date for a stored UTC/aware datetime."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = pytz.utc.localize(value)
    return value.astimezone(TURKEY_TZ).date()


RECEIPT_WIDTH_OPTIONS = [
    ("58mm", "58 mm termal yazıcı"),
    ("80mm", "80 mm termal yazıcı"),
    ("A4", "A4 yazıcı / normal kâğıt"),
]


def _is_pro_user(user=None) -> bool:
    user = user or current_user
    return bool(getattr(user, "is_pro_active", False))


def _can_use_whatsapp(user=None) -> bool:
    return bool(getattr(user or current_user, "has_whatsapp_access", False))


def _can_use_multi_platform(user=None) -> bool:
    return bool(getattr(user or current_user, "has_multi_platform_access", False))


def _cost_input_redirect():
    endpoint = "dashboard.product_cost_entry" if request.form.get("return_to") == "entry" else "dashboard.product_costs"
    return redirect(url_for(endpoint))


def _active_integration_count(exclude_id: int = None) -> int:
    query = Integration.query.filter_by(user_id=current_user.id, is_active=True)
    if exclude_id:
        query = query.filter(Integration.id != exclude_id)
    return query.count()


def _can_enable_platform(existing: Integration = None) -> bool:
    if _can_use_multi_platform():
        return True
    if existing and existing.is_active:
        return True
    return _active_integration_count(existing.id if existing else None) < 1


def _force_free_notification_channel():
    if not _can_use_whatsapp() and (current_user.notification_channel or "telegram") != "telegram":
        current_user.notification_channel = "telegram"


@dashboard_bp.route("/")
@login_required
def index():
    integrations = Integration.query.filter_by(user_id=current_user.id).all()
    recent = (Order.query.filter_by(user_id=current_user.id)
              .order_by(Order.created_at.desc()).limit(10).all())
    today_count = None
    onboarding = None if current_user.is_demo else _onboarding_steps(integrations, has_order=bool(recent))
    today_local = datetime.now(TURKEY_TZ).date()
    day_start = TURKEY_TZ.localize(datetime.combine(today_local, datetime.min.time())).astimezone(pytz.utc).replace(tzinfo=None)
    todays = Order.query.filter(Order.user_id == current_user.id, Order.created_at >= day_start).all()
    todays_valid = [o for o in todays if not _is_cancelled_order(o) and not _is_refunded_order(o)]
    today_stats = {
        "orders": len(todays_valid),
        "revenue": sum(o.total_price or 0 for o in todays_valid)
                   - sum(a for _o, a in claim_refunds(todays_valid, [o for o in todays if _is_refunded_order(o)])),
        "active": (Order.query.filter(Order.user_id == current_user.id, Order.active_hidden_at.is_(None))
                   .filter(or_(Order.status.is_(None), ~Order.status.in_(sorted(ACTIVE_EXCLUDED_STATUSES))))
                   .count()),
    }
    hero = _today_hero(todays, _daily_target(current_user.id), compare=request.args.get("kiyas", ""),
                       platforms=[i.platform for i in integrations if i.is_active])
    today_profit = None
    loss_alert = None
    if recent:
        try:
            import profit_report
            today = datetime.now(TURKEY_TZ).date()
            week = profit_report.compute(current_user.id, today - timedelta(days=6), today)
            if todays_valid and week["cost"]:
                today_profit = profit_report.compute(current_user.id, today, today)["profit"]
            if week["loss_products"]:
                loss_alert = {"count": len(week["loss_products"]),
                              "total": sum(p["profit"] for p in week["loss_products"]),
                              "names": [p["name"] for p in week["loss_products"][:3]],
                              "week": (today - timedelta(days=today.weekday())).isoformat()}
        except Exception:  # noqa: BLE001 — uyarı ana sayfayı asla bozmamalı
            current_app.logger.exception("Zarar uyarısı hesaplanamadı user_id=%s", current_user.id)
    return render_template("dashboard/index.html",
                           integrations=integrations, recent_orders=recent,
                           today_count=today_count, onboarding=onboarding,
                           loss_alert=loss_alert, today_stats=today_stats, hero=hero, today_profit=today_profit,
                           show_loss_details=_is_pro_user() or _can_use_multi_platform())


def _daily_target(user_id: int):
    """Günlük ciro hedefi (TL) ya da None."""
    raw = AppState.get(f"daily_target:{user_id}") or ""
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def _platform_split(platforms, today_ev, last_ev, now_hour) -> dict:
    """Her platformun bugünkü cirosu, kıyas gününün AYNI SAATİYLE yan yana.

    %15'ten ya da 250 TL'den küçük fark "normal" sayılır; tek siparişlik oynama kırmızı yanmasın."""
    rows = {p: {"platform": p, "total": 0.0, "orders": 0, "last": 0.0, "last_orders": 0} for p in platforms}
    for ev, total, count in ((today_ev, "total", "orders"),
                             ([e for e in last_ev if e[0] <= now_hour], "last", "last_orders")):
        for _hour, value, platform in ev:
            row = rows.setdefault(platform, {"platform": platform, "total": 0.0, "orders": 0, "last": 0.0, "last_orders": 0})
            row[total] += value
            row[count] += 1
    peak = max([max(r["total"], r["last"]) for r in rows.values()] + [0]) or 1
    for r in rows.values():
        r["diff"] = r["total"] - r["last"]
        r["change"] = r["diff"] / r["last"] * 100 if r["last"] > 0 else None
        small = abs(r["diff"]) < 250 or (r["change"] is not None and abs(r["change"]) < 15)
        r["state"] = "same" if small else ("up" if r["diff"] > 0 else "down")
        r["bar"], r["mark"] = max(0, r["total"]) / peak * 100, max(0, r["last"]) / peak * 100
    out = sorted(rows.values(), key=lambda r: (-max(r["total"], r["last"]), r["platform"]))
    worst = min(out, key=lambda r: r["diff"], default=None)
    best = max(out, key=lambda r: r["diff"], default=None)
    return {"rows": out,
            "worst": worst if worst and worst["state"] == "down" else None,
            "best": best if best and best["state"] == "up" else None}


def _same_day_last_month(day):
    """24 Aralık -> 24 Kasım; o gün yoksa ayın son günü (31 Mart -> 28/29 Şubat)."""
    last = day.replace(day=1) - timedelta(days=1)
    return last.replace(day=min(day.day, last.day))


def _today_hero(todays: list, target=None, now=None, platforms=(), compare="") -> dict:
    """Ana ekrandaki "bugün" kartı: saat saat biriken ciro ve kıyas günü.

    Kıyas günü geçen haftanın aynı günü, compare="ay" ise geçen ayın aynı tarihi."""
    now = now or datetime.now(TURKEY_TZ)
    today = now.date()
    monthly = compare == "ay"
    last_day = _same_day_last_month(today) if monthly else today - timedelta(days=7)
    since, until = _utc_day_bounds(last_day, last_day)
    last = Order.query.filter(Order.user_id == current_user.id, Order.created_at >= since,
                              Order.created_at < until).all()

    def events(orders):
        """[(gün içindeki saat, tutar, platform)] — iptal/iade hariç, kısmi iadeler düşülmüş."""
        valid = [o for o in orders if not _is_cancelled_order(o) and not _is_refunded_order(o)]
        back = {}
        for order, amount in claim_refunds(valid, [o for o in orders if _is_refunded_order(o)]):
            back[order.id] = back.get(order.id, 0) + amount
        out = []
        for o in valid:
            local = to_local(o.created_at)
            out.append((local.hour + local.minute / 60, float(o.total_price or 0) - back.get(o.id, 0), o.platform or ""))
        return sorted(out)

    now_hour = now.hour + now.minute / 60
    today_ev, last_ev = events(todays), events(last)
    total = sum(v for _h, v, _p in today_ev)
    last_now = sum(v for h, v, _p in last_ev if h <= now_hour)
    hours = [h for h, _v, _p in today_ev + last_ev]
    first = min([8] + [int(h) for h in hours])

    def series(ev, end):
        """Saat başlarındaki birikimli toplam; bugün için son nokta şu an."""
        marks = [float(h) for h in range(first, 25) if h <= end]
        if end < 24 and (not marks or marks[-1] < end):
            marks.append(end)
        return [[round(m, 2), round(sum(v for h, v, _p in ev if h <= m), 2)] for m in marks]

    today_s, last_s = series(today_ev, max(now_hour, first)), series(last_ev, 24)
    peak = max([v for _h, v in today_s + last_s] + [0])
    width, height, top = 600.0, 150.0, 12.0

    def points(values):
        return [(round((h - first) / (24 - first) * width, 1),
                 round(height - v / peak * (height - top), 1)) for h, v in values] if peak else []

    tp, lp = points(today_s), points(last_s)
    line = lambda pts: "M" + " L".join(f"{x},{y}" for x, y in pts) if len(pts) > 1 else ""   # noqa: E731
    return {
        "date": day_text(today), "compare": "ay" if monthly else "hafta",
        "last_name": day_text(last_day) if monthly else f"geçen {DAYS_TR[last_day.weekday()].casefold()}",
        "last_short": "geçen ay" if monthly else f"geçen {DAYS_TR[last_day.weekday()].casefold()}",
        "greeting": ("Günaydın" if 5 <= now.hour < 12 else "İyi günler" if 12 <= now.hour < 18 else "İyi akşamlar"),
        "total": total, "last_now": last_now, "last_total": sum(v for _h, v, _p in last_ev),
        "split": _platform_split(platforms, today_ev, last_ev, now_hour),
        "change": (total - last_now) / last_now * 100 if last_now else None,
        "target": target, "target_pct": min(100, total / target * 100) if target else None,
        "target_left": max(0, target - total) if target else None,
        "today": today_s, "last": last_s, "first": first,
        "has_chart": bool(peak), "has_last": bool(last_ev),
        "line": line(tp), "last_line": line(lp), "dot": tp[-1] if tp else None,
        "area": f"{line(tp)} L{tp[-1][0]},{height} L{tp[0][0]},{height} Z" if len(tp) > 1 else "",
    }


@dashboard_bp.route("/hedef", methods=["POST"])
@login_required
def daily_target():
    """Günlük ciro hedefi; boş bırakılırsa kaldırılır."""
    raw = (request.form.get("target") or "").strip()
    try:
        value = int(parse_amount(raw, 0, 10_000_000)) if raw else 0
    except ValueError:
        flash("Hedefi sayı olarak yaz (ör. 5.000).", "warning")
        return redirect(url_for("dashboard.index"))
    AppState.set(f"daily_target:{current_user.id}", str(value or ""))
    flash(f"Günlük hedef {money_text(value)} olarak kaydedildi." if value else "Günlük hedef kaldırıldı.", "success")
    return redirect(url_for("dashboard.index"))


@dashboard_bp.route("/ses", methods=["POST"])
@login_required
def order_sound():
    """Üst çubuktaki ses düğmesi: tercih hesapta kalır, sayfa değişince sıfırlanmaz."""
    current_user.order_popup_sound_enabled = request.form.get("on") == "1"
    db.session.commit()
    return jsonify({"ok": True, "on": bool(current_user.order_popup_sound_enabled)})


def _onboarding_steps(integrations, has_order: bool) -> dict:
    """Panel ana sayfasındaki kurulum kontrol listesi."""
    has_cost = db.session.query(ProductCost.id).filter_by(user_id=current_user.id).first() is not None
    has_commission = (db.session.query(PlatformCommission.id)
                      .filter(PlatformCommission.user_id == current_user.id,
                              PlatformCommission.percentage > 0).first() is not None)
    notify_ready = current_user.telegram_connected or bool(
        current_user.whatsapp_number and _can_use_whatsapp()
        and (current_user.notification_channel or "telegram") in ("whatsapp", "both")
    )
    # İlk adım hesabı açmak: kullanıcı yolun başında değil, bir adım ilerde başlar.
    trial_days = int(current_app.config.get("TRIAL_DAYS", 0) or 0)
    steps = [{"key": "account", "done": True, "title": "Hesabını aç",
              "desc": f"{trial_days} gün Pro açık." if trial_days else ""}]
    if current_app.config.get("SMTP_HOST"):
        steps.append({
            "key": "email", "done": current_user.email_verified,
            "title": "E-posta adresini doğrula",
            "desc": "Şifreni unutursan hesabına geri dönebilmen için.",
            "action": "resend_verification",
        })
    steps += [
        {"key": "notify", "done": notify_ready,
         "title": "Bildirim kanalını bağla",
         "desc": "Telegram'ı tek tıkla, WhatsApp'ı numaranla bağla; siparişler telefonuna düşsün.",
         "channels": True, "whatsapp_allowed": _can_use_whatsapp()},
        {"key": "platform", "done": bool(integrations),
         "title": "İlk platformunu bağla",
         "desc": "API bilgilerini gir, bağlantıyı test edip kaydedelim.",
         "platforms": True},
        {"key": "order", "done": has_order,
         "title": "İlk siparişini al",
         "desc": "Platform bağlandıktan sonra yeni sipariş en geç 30 sn içinde panelde ve telefonunda.",
         "url": url_for("dashboard.active_orders"), "cta": "Aktif siparişler"},
        {"key": "cost", "done": has_cost,
         "title": "Ürün maliyetlerini gir",
         "desc": "En çok satan 5 ürünün maliyetini girmen gerçek kârı görmek için yeterli.",
         "url": url_for("dashboard.product_cost_entry"), "cta": "Maliyet gir"},
        {"key": "commission", "done": has_commission,
         "title": "Platform komisyon oranını gir",
         "desc": "Komisyon sonrası kârın günlük olarak hesaplansın.",
         "url": url_for("dashboard.product_cost_entry"), "cta": "Komisyon gir"},
    ]
    done = sum(1 for s in steps if s["done"])
    next_step = next((s["key"] for s in steps if not s["done"]), None)
    return {"steps": steps, "done": done, "total": len(steps), "next": next_step,
            "remaining": len(steps) - done,
            "percent": int(done * 100 / len(steps)) if steps else 100,
            "complete": done == len(steps)}


# ── Telegram bağlama ────────────────────────────────────────────────────────

@dashboard_bp.route("/telegram")
@login_required
def connect_telegram():
    token = current_user.ensure_link_token()
    db.session.commit()
    bot_username = current_app.config.get("TELEGRAM_BOT_USERNAME", "")
    deep_link = f"https://t.me/{bot_username}?start={token}" if bot_username else ""
    return render_template("dashboard/connect_telegram.html",
                           deep_link=deep_link, bot_username=bot_username)


@dashboard_bp.route("/telegram/yenile", methods=["POST"])
@login_required
def reset_telegram():
    """Bağlantıyı sıfırla (yeni link üret, mevcut chat bağını kaldır)."""
    current_user.telegram_chat_id = None
    current_user.telegram_link_token = None
    current_user.ensure_link_token()
    db.session.commit()
    flash("Telegram bağlantısı sıfırlandı. Yeni linkle tekrar bağlanın.", "info")
    return redirect(url_for("dashboard.connect_telegram"))


# ── WhatsApp bağlama ────────────────────────────────────────────────────────

@dashboard_bp.route("/whatsapp", methods=["GET", "POST"])
@login_required
def connect_whatsapp():
    if request.method == "POST":
        number  = request.form.get("whatsapp_number", "").strip()
        channel = request.form.get("notification_channel", "").strip()
        current_user.whatsapp_number = number or None
        if not _can_use_whatsapp() and channel in ("whatsapp", "both"):
            current_user.notification_channel = "telegram"
            flash("WhatsApp bildirimleri Pro planda kullanılabilir. Ücretsiz planda Telegram açık kalır.", "warning")
        elif channel in ("telegram", "whatsapp", "both"):
            current_user.notification_channel = channel
        db.session.commit()
        flash("WhatsApp ayarların kaydedildi.", "success")
        return redirect(url_for("dashboard.connect_whatsapp"))
    _force_free_notification_channel()
    db.session.commit()
    cfg = current_app.config
    whatsapp_status = {
        "access": _can_use_whatsapp(),
        "channel": (current_user.notification_channel or "telegram").lower(),
        "number": bool(current_user.whatsapp_number),
        "token": bool(cfg.get("WHATSAPP_ACCESS_TOKEN")),
        "phone_number_id": bool(cfg.get("WHATSAPP_PHONE_NUMBER_ID")),
        "template": cfg.get("WHATSAPP_TEMPLATE_NAME", "siparis_bildirim"),
        "report_template": cfg.get("WHATSAPP_REPORT_TEMPLATE_NAME", "gunluk_raporr"),
        "language": cfg.get("WHATSAPP_TEMPLATE_LANG", "tr"),
        "version": cfg.get("WHATSAPP_API_VERSION", "v21.0"),
        "webhook_url": url_for("webhooks.whatsapp_status_webhook", _external=True),
        "webhook_verify_token": bool(cfg.get("WHATSAPP_WEBHOOK_VERIFY_TOKEN")),
        "app_secret": bool(cfg.get("WHATSAPP_APP_SECRET")),
        "last_status": current_user.whatsapp_last_status or "",
        "last_status_at": current_user.whatsapp_last_status_at,
        "last_error": current_user.whatsapp_last_error or "",
    }
    return render_template(
        "dashboard/connect_whatsapp.html",
        can_use_whatsapp=_can_use_whatsapp(),
        whatsapp_status=whatsapp_status,
    )


@dashboard_bp.route("/whatsapp/test", methods=["POST"])
@login_required
def test_whatsapp():
    """WhatsApp'a örnek sipariş bildirimi gönderir (şablon → serbest metin fallback)."""
    if not _can_use_whatsapp():
        flash("WhatsApp test bildirimi Pro planda kullanılabilir.", "warning")
        return redirect(url_for("dashboard.connect_whatsapp"))
    from notifications import whatsapp
    cfg = current_app.config
    num = current_user.whatsapp_number
    tok = cfg.get("WHATSAPP_ACCESS_TOKEN")
    pnid = cfg.get("WHATSAPP_PHONE_NUMBER_ID")
    print(
        "[WHATSAPP TEST] user=%s number=%s token=%s phone_number_id=%s template=%s lang=%s"
        % (
            current_user.id,
            bool(num),
            bool(tok),
            bool(pnid),
            cfg.get("WHATSAPP_TEMPLATE_NAME", "siparis_bildirim"),
            cfg.get("WHATSAPP_TEMPLATE_LANG", "tr"),
        )
    )
    if not (num and tok and pnid):
        flash("WhatsApp numarası veya sistem yapılandırması eksik.", "warning")
        return redirect(url_for("dashboard.connect_whatsapp"))
    ver = cfg.get("WHATSAPP_API_VERSION", "v21.0")
    ok, result = whatsapp.send_template(
        num, cfg.get("WHATSAPP_TEMPLATE_NAME", "siparis_bildirim"),
        cfg.get("WHATSAPP_TEMPLATE_LANG", "tr"),
        ["Test bildirimi", "TEST-001", "Örnek ürün x1", "0,00 ₺"], tok, pnid, ver)
    if ok:
        record_whatsapp_result(
            current_user,
            "accepted",
            message_id=result if isinstance(result, str) and result.startswith("wamid.") else None,
        )
    else:
        template_error = result
        ok, fallback_result = whatsapp.send_text(
            num,
            "🔔 Test — WhatsApp bildirimlerin çalışıyor! (SiparişGeldi)",
            tok,
            pnid,
            ver,
        )
        if ok:
            result = fallback_result
            record_whatsapp_result(
                current_user,
                "accepted",
                message_id=result if isinstance(result, str) and result.startswith("wamid.") else None,
            )
        else:
            result = f"{template_error} | Serbest metin: {fallback_result}"
            record_whatsapp_result(current_user, "failed", error=result)
    flash("✅ WhatsApp test mesajı gönderildi." if ok else f"⚠️ Gönderilemedi: {result}",
          "success" if ok else "warning")
    return redirect(url_for("dashboard.connect_whatsapp"))


@dashboard_bp.route("/whatsapp/test-rapor", methods=["POST"])
@login_required
def test_whatsapp_report():
    """WhatsApp rapor şablonunu ayrıca test eder."""
    if not _can_use_whatsapp():
        flash("WhatsApp rapor testi Pro planda kullanılabilir.", "warning")
        return redirect(url_for("dashboard.connect_whatsapp"))
    from notifications import whatsapp
    cfg = current_app.config
    num = current_user.whatsapp_number
    tok = cfg.get("WHATSAPP_ACCESS_TOKEN")
    pnid = cfg.get("WHATSAPP_PHONE_NUMBER_ID")
    template = cfg.get("WHATSAPP_REPORT_TEMPLATE_NAME", "gunluk_raporr")
    lang = cfg.get("WHATSAPP_TEMPLATE_LANG", "tr")
    print(
        "[WHATSAPP RAPOR TEST] user=%s number=%s token=%s phone_number_id=%s template=%s lang=%s"
        % (current_user.id, bool(num), bool(tok), bool(pnid), template, lang)
    )
    if not (num and tok and pnid):
        flash("WhatsApp numarası veya sistem yapılandırması eksik.", "warning")
        return redirect(url_for("dashboard.connect_whatsapp"))
    ok, result = whatsapp.send_template(
        num,
        template,
        lang,
        [
            f"Günlük · Test · {datetime.now(TURKEY_TZ).strftime('%d.%m.%Y')} · 1 geçerli, 0 iptal, 0 iade",
            "Test ürün x1",
            "100,00 ₺",
        ],
        tok,
        pnid,
        cfg.get("WHATSAPP_API_VERSION", "v21.0"),
    )
    if ok:
        record_whatsapp_result(
            current_user,
            "accepted",
            message_id=result if isinstance(result, str) and result.startswith("wamid.") else None,
        )
    else:
        record_whatsapp_result(current_user, "failed", error=result)
    flash("✅ WhatsApp rapor test mesajı gönderildi." if ok else f"⚠️ Rapor şablonu gönderilemedi: {result}",
          "success" if ok else "warning")
    return redirect(url_for("dashboard.connect_whatsapp"))


@dashboard_bp.route("/rapor/test", methods=["POST"])
@login_required
def test_report():
    """Kullanıcının aktif entegrasyonları için günlük raporu hemen tetikler."""
    from datetime import datetime
    import pytz
    from worker import _period_orders, _send_period_report
    TZ = pytz.timezone("Europe/Istanbul")
    today = datetime.now(TZ).date()
    intgs = Integration.query.filter_by(user_id=current_user.id, is_active=True).all()
    if not intgs:
        flash("Önce bir platform (TrendyolGo/Migros) bağla.", "warning")
        return redirect(url_for("dashboard.index"))
    count = 0
    for intg in intgs:
        try:
            start = TZ.localize(datetime.combine(today, datetime.min.time()))
            orders = _period_orders(intg, start)
            _send_period_report(intg, "Günlük", today.strftime('%d.%m.%Y'), orders)
            count += 1
        except Exception as e:
            print(f"[RAPOR TEST] Hata user={current_user.id}: {e}")
    flash(f"✅ {count} platform için test raporu gönderildi — kanalını kontrol et.", "success")
    return redirect(url_for("dashboard.index"))


# ── TrendyolGo ──────────────────────────────────────────────────────────────

@dashboard_bp.route("/trendyolgo", methods=["GET", "POST"])
@login_required
def trendyolgo_setup():
    return _trendyolgo_setup(TGO_FOOD_PLATFORM, "dashboard.trendyolgo_setup", "dashboard/trendyolgo_setup.html")


@dashboard_bp.route("/trendyolgo-market", methods=["GET", "POST"])
@login_required
def trendyolgo_market_setup():
    return _trendyolgo_setup(TGO_MARKET_PLATFORM, "dashboard.trendyolgo_market_setup", "dashboard/trendyolgo_market_setup.html")


def _trendyolgo_setup(platform: str, endpoint: str, template: str):
    intg = Integration.query.filter_by(user_id=current_user.id, platform=platform).first()
    service = _tgo_service_for_platform(platform)

    if request.method == "POST":
        supplier_id = request.form.get("supplier_id", "").strip()
        store_id    = request.form.get("store_id", "").strip()
        api_key     = request.form.get("api_key", "").strip()
        api_secret  = request.form.get("api_secret", "").strip()
        has_saved_credentials = bool(intg and intg._tgo_api_key and intg._tgo_api_secret)

        if not _can_enable_platform(intg):
            flash("Ücretsiz planda 1 platform bağlayabilirsin. WhatsApp ve çoklu platform için Pro plana geç.", "warning")
            return render_template(template, intg=intg)

        if not supplier_id or (not has_saved_credentials and (not api_key or not api_secret)):
            flash("Tüm alanlar zorunludur.", "danger")
            return render_template(template, intg=intg)

        test_api_key = api_key or (intg.tgo_api_key if intg else None)
        test_api_secret = api_secret or (intg.tgo_api_secret if intg else None)
        if not test_api_key or not test_api_secret:
            flash("API anahtarları kayıtlı değil, lütfen giriniz.", "danger")
            return render_template(template, intg=intg)

        ok, msg, stores = tgo.test_connection(supplier_id, test_api_key, test_api_secret, service=service)
        if not ok:
            flash(f"API bağlantısı başarısız: {msg}", "danger")
            return render_template(template, intg=intg)

        if not intg:
            intg = Integration(user_id=current_user.id, platform=platform)
            db.session.add(intg)

        if platform == TGO_MARKET_PLATFORM:
            msg = msg.replace("restoran", "market")
            found = [str(s.get("storeId") or s.get("id")) for s in stores
                     if isinstance(s, dict) and (s.get("storeId") or s.get("id"))]
            if not store_id and len(found) == 1:
                store_id = found[0]       # tek şube varsa kullanıcı numarayı aramasın
        intg.tgo_supplier_id = supplier_id
        intg.tgo_store_id    = store_id
        if api_key:
            intg.tgo_api_key     = api_key
        if api_secret:
            intg.tgo_api_secret  = api_secret
        intg.is_active       = True
        db.session.commit()

        flash(f"✅ TrendyolGo bağlandı! {msg}", "success")
        if not current_user.telegram_connected:
            flash("Bildirim alabilmek için Telegram'ı da bağlayın.", "warning")
        return redirect(url_for(endpoint))

    return render_template(template, intg=intg)


@dashboard_bp.route("/trendyolgo/store-status", methods=["POST"])
@login_required
def update_trendyolgo_store_status():
    platform = _tgo_platform_from_form()
    intg = Integration.query.filter_by(user_id=current_user.id, platform=platform, is_active=True).first_or_404()
    action = request.form.get("action", "").strip()
    status = "OPEN" if action == "open" else "CLOSED" if action == "close" else ""
    if not status:
        flash("Geçersiz Trendyol Go restoran işlemi.", "warning")
        return redirect(_tgo_setup_url(platform))
    if not intg.tgo_supplier_id or not intg.tgo_store_id or not intg.tgo_api_key or not intg.tgo_api_secret:
        flash("Trendyol Go Supplier ID, Store ID ve API bilgileri eksik.", "danger")
        return redirect(_tgo_setup_url(platform))
    try:
        tgo.set_store_working_status(
            intg.tgo_supplier_id,
            intg.tgo_store_id,
            intg.tgo_api_key,
            intg.tgo_api_secret,
            status,
            service=_tgo_service_for_platform(platform),
        )
        intg.last_sync_at = datetime.utcnow()
        intg.last_error = None
        db.session.commit()
        flash("Trendyol Go restoran satışa açıldı." if status == "OPEN" else "Trendyol Go restoran satışa kapatıldı.", "success")
    except Exception as e:
        intg.last_error = f"Trendyol Go restoran işlemi: {e}"[:300]
        db.session.commit()
        flash(f"Trendyol Go restoran işlemi gönderilemedi: {e}", "danger")
    return redirect(_tgo_setup_url(platform))


@dashboard_bp.route("/trendyolgo/check-now", methods=["POST"])
@login_required
def check_trendyolgo_now():
    platform = _tgo_platform_from_form()
    intg = Integration.query.filter_by(user_id=current_user.id, platform=platform, is_active=True).first_or_404()
    if not intg.tgo_supplier_id or not intg.tgo_api_key or not intg.tgo_api_secret:
        flash("Trendyol Go API bilgileri eksik.", "danger")
        return redirect(_tgo_setup_url(platform))
    try:
        from worker import _process_tgo
        processed = _process_tgo(intg) or 0
        intg.last_sync_at = datetime.utcnow()
        intg.last_error = None
        db.session.commit()
        flash(f"Trendyol Go sipariş kontrolü çalıştı. {processed} sipariş bulundu/işlendi.", "success")
    except Exception as e:
        db.session.rollback()
        intg.last_error = f"Trendyol Go manuel kontrol: {e}"[:300]
        db.session.commit()
        flash(f"Trendyol Go kontrolü başarısız: {e}", "danger")
    return redirect(_tgo_setup_url(platform))


def _tgo_platform_from_form() -> str:
    return TGO_MARKET_PLATFORM if request.form.get("platform") == TGO_MARKET_PLATFORM else TGO_FOOD_PLATFORM


def _tgo_service_for_platform(platform: str) -> str:
    return tgo.SERVICE_GROCERY if platform == TGO_MARKET_PLATFORM else tgo.SERVICE_MEAL


def _tgo_setup_url(platform: str) -> str:
    endpoint = "dashboard.trendyolgo_market_setup" if platform == TGO_MARKET_PLATFORM else "dashboard.trendyolgo_setup"
    return url_for(endpoint)


@dashboard_bp.route("/trendyol-pazaryeri", methods=["GET", "POST"])
@login_required
def trendyol_marketplace_setup():
    intg = Integration.query.filter_by(user_id=current_user.id, platform=tmp.PLATFORM).first()

    if request.method == "POST":
        supplier_id = request.form.get("supplier_id", "").strip()
        integration_ref = request.form.get("integration_ref", "").strip()
        api_key = request.form.get("api_key", "").strip()
        api_secret = request.form.get("api_secret", "").strip()
        has_saved_credentials = bool(intg and intg._tmp_api_key and intg._tmp_api_secret)

        if not _can_enable_platform(intg):
            flash("Ücretsiz planda 1 platform bağlayabilirsin. WhatsApp ve çoklu platform için Pro plana geç.", "warning")
            return render_template("dashboard/trendyol_marketplace_setup.html", intg=intg, **_tmp_setup_context())

        if not supplier_id or (not has_saved_credentials and (not api_key or not api_secret)):
            flash("Satıcı ID, API Key ve API Secret zorunludur.", "danger")
            return render_template("dashboard/trendyol_marketplace_setup.html", intg=intg, **_tmp_setup_context())

        test_key = api_key or intg.tmp_api_key
        test_secret = api_secret or intg.tmp_api_secret
        ok, msg, _ = tmp.test_connection(
            supplier_id,
            test_key,
            test_secret,
            current_app.config.get("TRENDYOL_MARKETPLACE_API_BASE"),
        )
        if not ok:
            flash(f"API bağlantısı başarısız: {msg}", "danger")
            return render_template("dashboard/trendyol_marketplace_setup.html", intg=intg, **_tmp_setup_context())

        if not intg:
            intg = Integration(user_id=current_user.id, platform=tmp.PLATFORM)
            db.session.add(intg)

        intg.tmp_supplier_id = supplier_id
        intg.tmp_integration_ref = integration_ref or None
        if api_key:
            intg.tmp_api_key = api_key
        if api_secret:
            intg.tmp_api_secret = api_secret
        intg.is_active = True
        intg.last_error = None
        db.session.commit()

        flash(f"Trendyol Pazaryeri bağlandı! {msg}", "success")
        if not current_user.telegram_connected:
            flash("Bildirim alabilmek için Telegram'ı da bağlayın.", "warning")
        return redirect(url_for("dashboard.trendyol_marketplace_setup"))

    return render_template("dashboard/trendyol_marketplace_setup.html", intg=intg, **_tmp_setup_context())


def _tmp_setup_context() -> dict:
    return {
        "tmp_api_base": current_app.config.get("TRENDYOL_MARKETPLACE_API_BASE"),
        "tmp_webhook_url": url_for("webhooks.trendyol_marketplace_order", _external=True),
        "tmp_webhook_key_ready": bool(current_app.config.get("TRENDYOL_MARKETPLACE_WEBHOOK_API_KEY")),
    }


# ── Migros Yemek ────────────────────────────────────────────────────────────

@dashboard_bp.route("/yemeksepeti", methods=["GET", "POST"])
@login_required
def yemeksepeti_setup():
    intg = Integration.query.filter_by(user_id=current_user.id, platform=ys.PLATFORM).first()

    if request.method == "POST" and request.form.get("mode") in ("posentegra", "pos_switch"):
        return _save_posentegra_setup(intg)
    if request.method == "POST":
        chain_id = request.form.get("chain_id", "").strip()
        store_id = request.form.get("store_id", "").strip()
        vendor_id = request.form.get("remote_id", request.form.get("vendor_id", "")).strip()
        environment = request.form.get("environment", "live").strip().lower()
        client_id = request.form.get("client_id", "").strip()
        client_secret = request.form.get("client_secret", "").strip()

        if not _can_enable_platform(intg):
            flash("Ücretsiz planda 1 platform bağlayabilirsin. WhatsApp ve çoklu platform için Pro plana geç.", "warning")
            return render_template("dashboard/yemeksepeti_setup.html", intg=intg, **_ys_setup_context(intg))
        if not vendor_id and not store_id:
            flash("Yemeksepeti POS remoteId zorunludur.", "danger")
            return render_template("dashboard/yemeksepeti_setup.html", intg=intg, **_ys_setup_context(intg))
        if environment not in ("sandbox", "live"):
            environment = "live"

        if not intg:
            intg = Integration(user_id=current_user.id, platform=ys.PLATFORM)
            db.session.add(intg)
        intg.ys_chain_id = chain_id or None
        intg.ys_store_id = store_id or vendor_id
        intg.ys_vendor_id = vendor_id or store_id
        intg.ys_environment = environment
        keep_posentegra = intg.ys_mode == "posentegra" and bool(intg.pe_restaurant_id)
        if not keep_posentegra:
            intg.ys_mode = "pos"
        if client_id:
            intg.ys_client_id = client_id
        if client_secret:
            intg.ys_client_secret = client_secret
        intg.is_active = True
        intg.last_error = None
        db.session.commit()

        if keep_posentegra:
            flash("Yemeksepeti bilgileri kaydedildi. Siparişler PosEntegra üzerinden gelmeye devam ediyor; "
                  "resmi POS'a geçmek için PosEntegra kartındaki \"Resmi POS'a geç\" düğmesini kullan.", "success")
        else:
            flash("Yemeksepeti POS restoran kimliği kaydedildi. Sipariş endpoint'i bu remoteId için hazır.", "success")
        return redirect(url_for("dashboard.yemeksepeti_setup"))

    return render_template("dashboard/yemeksepeti_setup.html", intg=intg, **_ys_setup_context(intg))


@dashboard_bp.route("/yemeksepeti/test-connection", methods=["POST"])
@login_required
def test_yemeksepeti_connection():
    intg = Integration.query.filter_by(
        user_id=current_user.id, platform=ys.PLATFORM, is_active=True
    ).first()
    if not intg:
        flash("Önce Yemeksepeti mağaza bilgilerini kaydetmelisin.", "warning")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    username = current_app.config.get("YEMEKSEPETI_POS_USERNAME", "")
    password = current_app.config.get("YEMEKSEPETI_POS_PASSWORD", "")
    if not username or not password:
        flash("Yemeksepeti POS username/password bilgileri henüz tanımlanmadı.", "warning")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    try:
        ys.get_pos_access_token(
            username, password, intg.ys_environment or "live",
            current_app.config.get("YEMEKSEPETI_POS_API_BASE", ""),
        )
        intg.last_error = None
        intg.last_sync_at = datetime.utcnow()
        db.session.commit()
        flash("Yemeksepeti POS Middleware bağlantısı doğrulandı.", "success")
    except Exception as exc:
        intg.last_error = f"Yemeksepeti POS baglanti: {exc}"[:300]
        db.session.commit()
        flash("Yemeksepeti POS Middleware bağlantısı doğrulanamadı.", "danger")
    return redirect(url_for("dashboard.yemeksepeti_setup"))


@dashboard_bp.route("/yemeksepeti/restoran-durum", methods=["POST"])
@login_required
def update_yemeksepeti_vendor_status():
    intg = Integration.query.filter_by(
        user_id=current_user.id, platform=ys.PLATFORM, is_active=True
    ).first()
    if not intg:
        flash("Önce Yemeksepeti bağlantısını kaydetmelisin.", "warning")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    chain_code = intg.ys_chain_id or current_app.config.get("YEMEKSEPETI_POS_CHAIN_CODE", "")
    remote_id = intg.ys_vendor_id or intg.ys_store_id
    username = current_app.config.get("YEMEKSEPETI_POS_USERNAME", "")
    password = current_app.config.get("YEMEKSEPETI_POS_PASSWORD", "")
    status = request.form.get("status", "").strip().lower()
    if not chain_code or not remote_id or not username or not password:
        flash("Chain code, remoteId veya POS credential bilgileri eksik.", "warning")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    if status not in {"online", "offline"}:
        flash("Geçersiz POS erişilebilirlik durumu.", "warning")
        return redirect(url_for("dashboard.yemeksepeti_setup"))

    try:
        ys.set_pos_reachability(
            chain_code, remote_id, status == "online", username, password,
            intg.ys_environment or "live",
            current_app.config.get("YEMEKSEPETI_POS_API_BASE", ""),
        )
        intg.last_sync_at = datetime.utcnow()
        intg.last_error = None
        db.session.commit()
        flash(f"Yemeksepeti POS durumu gönderildi: {status}", "success")
    except Exception as e:
        intg.last_error = f"Yemeksepeti POS erisilebilirlik: {e}"[:300]
        db.session.commit()
        flash("Yemeksepeti POS durumu gönderilemedi.", "danger")
    return redirect(url_for("dashboard.yemeksepeti_setup"))


def _save_posentegra_setup(intg: Integration):
    if request.form.get("mode") == "pos_switch":
        if intg:
            intg.ys_mode = "pos"
            db.session.commit()
        flash("Yemeksepeti bağlantısı resmi POS (Delivery Hero) moduna alındı.", "success")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    restaurant_id = request.form.get("pe_restaurant_id", "").strip()[:100]
    api_key = request.form.get("pe_api_key", "").strip()
    if not _can_enable_platform(intg):
        flash("Ücretsiz planda 1 platform bağlayabilirsin. WhatsApp ve çoklu platform için Pro plana geç.", "warning")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    if not restaurant_id:
        flash("PosEntegra restoran ID zorunlu.", "danger")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    other = Integration.query.filter(Integration.platform == ys.PLATFORM, Integration.pe_restaurant_id == restaurant_id,
                                     Integration.user_id != current_user.id).first()
    if other:
        flash("Bu PosEntegra restoran ID başka bir hesaba bağlı.", "danger")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    if not intg:
        intg = Integration(user_id=current_user.id, platform=ys.PLATFORM)
        db.session.add(intg)
    intg.ys_mode = "posentegra"
    intg.pe_restaurant_id = restaurant_id
    if api_key:
        intg.pe_api_key = api_key
    elif request.form.get("clear_key") == "1":
        intg._pe_api_key = None
    intg.is_active = True
    intg.last_error = None
    db.session.commit()
    flash("PosEntegra bağlantısı kaydedildi. Webhook adresini PosEntegra paneline girmeyi unutma.", "success")
    return redirect(url_for("dashboard.yemeksepeti_setup"))


@dashboard_bp.route("/yemeksepeti/posentegra-cek", methods=["POST"])
@login_required
def import_posentegra_order():
    """Webhook'u kaçan bir siparişi PosEntegra API'sinden çekip kaydeder."""
    from routes.webhooks import process_posentegra_order, _posentegra_key
    intg = Integration.query.filter_by(user_id=current_user.id, platform=ys.PLATFORM).first()
    order_ref = re.sub(r"[^A-Za-z0-9_-]", "", request.form.get("pe_order_id", ""))[:64]
    if not intg or not intg.pe_restaurant_id:
        flash("Önce PosEntegra restoran ID'sini kaydet.", "warning")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    if not order_ref:
        flash("PosEntegra sipariş ID'sini yaz.", "warning")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    api_key = _posentegra_key(intg)
    try:
        detail = pe.get_order(api_key, order_ref, current_app.config.get("POSENTEGRA_API_BASE", ""))
    except pe.PosEntegraError as exc:
        flash(f"Sipariş PosEntegra'dan alınamadı: {exc}"[:240], "danger")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    if not isinstance(detail, dict) or not pe.has_details(detail):
        flash("PosEntegra bu sipariş için ürün bilgisi döndürmedi.", "danger")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    if pe.restaurant_id(detail) != intg.pe_restaurant_id:
        flash("Bu sipariş senin PosEntegra restoranına ait değil.", "danger")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    if not pe.internal_id(detail) and pe.internal_id({"id": order_ref}):
        detail = {**detail, "_id": order_ref}
    body, status = process_posentegra_order(intg, detail, "", "key")
    if status != 200:
        flash(f"Sipariş kaydedilemedi: {body.get('message', status)}", "danger")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    flash("Sipariş PosEntegra'dan çekildi ve kaydedildi.", "success")
    return redirect(url_for("dashboard.order_detail", order_id=int(body["pos_ticket"])))


@dashboard_bp.route("/yemeksepeti/posentegra-test", methods=["POST"])
@login_required
def test_posentegra_connection():
    intg = Integration.query.filter_by(user_id=current_user.id, platform=ys.PLATFORM).first()
    if not intg or not intg.pe_restaurant_id:
        flash("Önce PosEntegra restoran ID'sini kaydet.", "warning")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    key = intg.pe_api_key or current_app.config.get("POSENTEGRA_API_KEY", "")
    try:
        data = pe.restaurant_integrations(key, intg.pe_restaurant_id, current_app.config.get("POSENTEGRA_API_BASE", ""))
    except pe.PosEntegraError as exc:
        intg.last_error = f"PosEntegra test: {exc}"[:300]
        db.session.commit()
        flash(f"PosEntegra bağlantısı doğrulanamadı: {exc}", "danger")
        return redirect(url_for("dashboard.yemeksepeti_setup"))
    count = len(data) if isinstance(data, list) else (len(data.get("integrations") or []) if isinstance(data, dict) else 0)
    intg.last_sync_at, intg.last_error = datetime.utcnow(), None
    db.session.commit()
    flash(f"PosEntegra bağlantısı çalışıyor. Restoranda {count} platform entegrasyonu görünüyor.", "success")
    return redirect(url_for("dashboard.yemeksepeti_setup"))


def _ys_setup_context(intg: Integration = None) -> dict:
    return {
        "pe_webhook_url": url_for("webhooks.posentegra_webhook", _external=True),
        "pe_shared_key": bool(current_app.config.get("POSENTEGRA_API_KEY")),
        "ys_plugin_base_url": url_for("webhooks.yemeksepeti_pos_dispatch", remote_id="REMOTE_ID", _external=True).rsplit("/order/", 1)[0],
        "ys_pos_credentials_ready": bool(
            current_app.config.get("YEMEKSEPETI_POS_USERNAME")
            and current_app.config.get("YEMEKSEPETI_POS_PASSWORD")
            and current_app.config.get("YEMEKSEPETI_POS_JWT_SECRET")
        ),
        "ys_pos_base": ys.pos_api_base(
            (intg.ys_environment if intg else "live") or "live",
            current_app.config.get("YEMEKSEPETI_POS_API_BASE", ""),
        ),
    }


@dashboard_bp.route("/hepsiburada", methods=["GET", "POST"])
@login_required
def hepsiburada_setup():
    intg = Integration.query.filter_by(user_id=current_user.id, platform=hb.PLATFORM).first()

    if request.method == "POST":
        merchant_id = request.form.get("merchant_id", "").strip()
        username = request.form.get("username", "").strip()
        service_key = request.form.get("service_key", "").strip()
        environment = request.form.get("environment", "live").strip()
        auto_packaging = "auto_packaging" in request.form
        has_saved_service_key = bool(intg and intg._hb_service_key)

        if environment not in ("test", "live"):
            environment = "live"

        if not _can_enable_platform(intg):
            flash("Ücretsiz planda 1 platform bağlayabilirsin. WhatsApp ve çoklu platform için Pro plana geç.", "warning")
            return render_template("dashboard/hepsiburada_setup.html", intg=intg, **_hb_setup_context(intg))

        if not merchant_id or not username or (not has_saved_service_key and not service_key):
            flash("Mağaza ID, kullanıcı adı ve servis anahtarı zorunludur.", "danger")
            return render_template("dashboard/hepsiburada_setup.html", intg=intg, **_hb_setup_context(intg))

        test_service_key = service_key or intg.hb_service_key
        ok, msg, _ = hb.test_connection(
            merchant_id,
            username,
            test_service_key,
            environment,
            _hb_api_base(environment),
        )

        if not intg:
            intg = Integration(user_id=current_user.id, platform=hb.PLATFORM)
            db.session.add(intg)

        intg.hb_merchant_id = merchant_id
        intg.hb_username = username
        if service_key:
            intg.hb_service_key = service_key
        intg.hb_environment = environment
        intg.hb_auto_packaging = auto_packaging
        intg.is_active = True
        intg.last_error = None if ok else msg[:300]
        db.session.commit()

        if ok:
            flash(f"Hepsiburada bağlandı! {msg}", "success")
        else:
            flash(f"Bilgiler kaydedildi ama API doğrulanamadı: {msg}. Yetki yeni verildiyse Hepsiburada tarafında 2 saate kadar beklemek gerekebilir.", "warning")
        if not current_user.telegram_connected:
            flash("Bildirim alabilmek için Telegram'ı da bağlayın.", "warning")
        return redirect(url_for("dashboard.hepsiburada_setup"))

    return render_template("dashboard/hepsiburada_setup.html", intg=intg, **_hb_setup_context(intg))


def _hb_api_base(environment: str) -> str:
    if environment == "test":
        return current_app.config.get("HEPSIBURADA_API_BASE_TEST")
    return current_app.config.get("HEPSIBURADA_API_BASE_LIVE")


def _hb_setup_context(intg: Integration = None) -> dict:
    environment = (intg.hb_environment if intg else "live") or "live"
    return {
        "hb_api_base_test": current_app.config.get("HEPSIBURADA_API_BASE_TEST"),
        "hb_api_base_live": current_app.config.get("HEPSIBURADA_API_BASE_LIVE"),
        "hb_active_base": _hb_api_base(environment),
        "hb_stub_base": current_app.config.get("HEPSIBURADA_STUB_API_BASE"),
    }


@dashboard_bp.route("/migros", methods=["GET", "POST"])
@login_required
def migros_setup():
    intg = Integration.query.filter_by(user_id=current_user.id, platform="migros").first()

    if request.method == "POST":
        api_key  = request.form.get("api_key", "").strip()
        store_id = request.form.get("store_id", "").strip()
        group_id = request.form.get("group_id", "").strip()
        warehouse_id = request.form.get("warehouse_id", "").strip()
        has_saved_api_key = bool(intg and intg._migros_api_key)

        if not _can_enable_platform(intg):
            flash("Ücretsiz planda 1 platform bağlayabilirsin. WhatsApp ve çoklu platform için Pro plana geç.", "warning")
            return render_template("dashboard/migros_setup.html", intg=intg, **_migros_setup_context(intg))

        if (not has_saved_api_key and not api_key) or not store_id:
            flash("Restoran API Key ve Store (Restoran) ID zorunludur.", "danger")
            return render_template("dashboard/migros_setup.html", intg=intg, **_migros_setup_context(intg))

        conflict = _find_migros_store_conflict(store_id, intg.id if intg else None)
        if conflict:
            flash("Bu Store (Restoran) ID başka bir hesapta kayıtlı. Siparişlerin yanlış hesaba düşmemesi için kayıt engellendi.", "danger")
            return render_template("dashboard/migros_setup.html", intg=intg, **_migros_setup_context(intg))

        # Bağlantıyı doğrula (GetStoreGroups — şifreleme gerektirmez, sadece api key)
        secret = current_app.config.get("MIGROS_SECRET_KEY", "")
        migros_api_base = current_app.config.get("MIGROS_API_BASE")
        test_api_key = api_key or (intg.migros_api_key if intg else None)
        if not test_api_key:
            flash("API key kayıtlarda yok. Lütfen giriniz.", "danger")
            return render_template("dashboard/migros_setup.html", intg=intg, **_migros_setup_context(intg))
        ok, msg, _ = migros.test_connection(test_api_key, secret, migros_api_base)

        if not intg:
            intg = Integration(user_id=current_user.id, platform="migros")
            db.session.add(intg)

        if api_key:
            intg.migros_api_key  = api_key
        intg.migros_store_id = store_id
        intg.migros_group_id = group_id
        intg.migros_warehouse_id = warehouse_id
        intg.is_active       = True
        db.session.commit()

        if ok:
            flash(f"✅ Migros Yemek bağlandı! {msg}", "success")
        else:
            flash(f"⚠️ Bilgiler kaydedildi ama API doğrulanamadı: {msg} "
                  f"(API base URL — test/canlı ortamı kontrol et). Webhook'lar yine de çalışır.", "warning")
        if not current_user.telegram_connected:
            flash("Bildirim alabilmek için Telegram'ı da bağlayın.", "warning")
        return redirect(url_for("dashboard.migros_setup"))

    return render_template("dashboard/migros_setup.html", intg=intg, **_migros_setup_context(intg))


@dashboard_bp.route("/migros/store-status", methods=["POST"])
@login_required
def update_migros_store_status():
    intg = Integration.query.filter_by(user_id=current_user.id, platform="migros", is_active=True).first_or_404()
    action = request.form.get("action", "").strip()
    active = action == "activate"
    if action not in {"activate", "deactivate"}:
        flash("Geçersiz Migros restoran işlemi.", "warning")
        return redirect(url_for("dashboard.migros_setup"))
    secret = current_app.config.get("MIGROS_SECRET_KEY", "")
    if not secret:
        flash("MIGROS_SECRET_KEY Railway tarafında tanımlı değil.", "danger")
        return redirect(url_for("dashboard.migros_setup"))
    try:
        migros.set_store_status(
            intg.migros_store_id,
            intg.migros_api_key,
            secret,
            current_app.config.get("MIGROS_API_BASE"),
            active=active,
            warehouse_id=intg.migros_warehouse_id,
        )
        intg.last_sync_at = datetime.utcnow()
        intg.last_error = None
        db.session.commit()
        flash("Migros restoran satışa açıldı." if active else "Migros restoran satışa kapatıldı.", "success")
    except Exception as e:
        intg.last_error = f"Migros restoran işlemi: {e}"[:300]
        db.session.commit()
        flash(f"Migros restoran işlemi gönderilemedi: {e}", "danger")
    return redirect(url_for("dashboard.migros_setup"))


def _find_migros_store_conflict(store_id: str, current_integration_id: int = None) -> Integration:
    query = Integration.query.filter(
        Integration.platform == "migros",
        Integration.migros_store_id == str(store_id).strip(),
    )
    if current_integration_id:
        query = query.filter(Integration.id != current_integration_id)
    return query.first()


def _migros_setup_context(intg: Integration = None) -> dict:
    migros_api_base = current_app.config.get("MIGROS_API_BASE")
    return {
        "webhook_urls": _migros_webhook_urls(),
        "migros_api_base": migros_api_base,
        "go_live_checks": _migros_go_live_checks(intg, migros_api_base),
    }


def _migros_go_live_checks(intg: Integration = None, migros_api_base: str = "") -> list:
    webhook_urls = _migros_webhook_urls()
    auth_ready = bool(current_app.config.get("MIGROS_WEBHOOK_USER") and current_app.config.get("MIGROS_WEBHOOK_PASS"))
    has_https = all(str(url).startswith("https://") for url in webhook_urls.values())
    has_store_id = bool(intg and intg.migros_store_id)
    has_api_key = bool(intg and intg._migros_api_key)
    has_sync = bool(intg and intg.last_sync_at)
    has_error = bool(intg and intg.last_error)
    duplicate = _find_migros_store_conflict(intg.migros_store_id, intg.id) if has_store_id else None

    return [
        {
            "label": "Webhook URL",
            "state": "ok" if has_https else "warn",
            "text": "HTTPS adresler hazır" if has_https else "Webhook adreslerini HTTPS olarak paylaşın",
        },
        {
            "label": "Basic Auth",
            "state": "ok" if auth_ready else "danger",
            "text": "Kullanıcı/parola tanımlı" if auth_ready else "MIGROS_WEBHOOK_USER/PASS eksik",
        },
        {
            "label": "Store ID eşleşmesi",
            "state": "ok" if has_store_id and not duplicate else ("danger" if duplicate else "warn"),
            "text": "Bu hesaba bağlı ve tekil" if has_store_id and not duplicate else ("Başka hesapta da kayıtlı" if duplicate else "Store ID henüz girilmedi"),
        },
        {
            "label": "API doğrulama",
            "state": "ok" if has_api_key else "warn",
            "text": f"Base URL: {migros_api_base}" if has_api_key else "Restoran API Key kaydedilmedi",
        },
        {
            "label": "Son webhook",
            "state": "ok" if has_sync else "warn",
            "text": to_local(intg.last_sync_at).strftime("%d.%m.%Y %H:%M") if has_sync else "Henüz webhook alınmadı",
        },
        {
            "label": "Son hata",
            "state": "danger" if has_error else "ok",
            "text": intg.last_error if has_error else "Hata yok",
        },
    ]


def _migros_webhook_urls():
    """Migros'a iletilecek FİRMA seviyesi webhook URL'leri (herkes için aynı)."""
    return {
        "order_created":  url_for("webhooks.migros_order_created", _external=True),
        "order_canceled": url_for("webhooks.migros_order_canceled", _external=True),
        "delivery_status": url_for("webhooks.migros_delivery_status", _external=True),
    }


@dashboard_bp.route("/getir", methods=["GET", "POST"])
@login_required
def getir_setup():
    intg = Integration.query.filter_by(user_id=current_user.id, platform="getir").first()

    if request.method == "POST":
        restaurant_id = request.form.get("restaurant_id", "").strip()
        restaurant_name = request.form.get("restaurant_name", "").strip()
        restaurant_secret_key = request.form.get("restaurant_secret_key", "").strip()
        has_saved_secret = bool(intg and intg._getir_restaurant_secret_key)

        if not _can_enable_platform(intg):
            flash("Ücretsiz planda 1 platform bağlayabilirsin. WhatsApp ve çoklu platform için Pro plana geç.", "warning")
            return render_template("dashboard/getir_setup.html", intg=intg, **_getir_setup_context(intg))

        if not restaurant_secret_key and not has_saved_secret:
            flash("Restaurant Secret Key zorunludur.", "danger")
            return render_template("dashboard/getir_setup.html", intg=intg, **_getir_setup_context(intg))

        conflict = _find_getir_restaurant_conflict(restaurant_id, restaurant_secret_key, intg.id if intg else None)
        if conflict:
            flash("Bu Getir restoran bilgisi başka bir hesapta kayıtlı. Siparişlerin yanlış hesaba düşmemesi için kayıt engellendi.", "danger")
            return render_template("dashboard/getir_setup.html", intg=intg, **_getir_setup_context(intg))

        if not intg:
            intg = Integration(user_id=current_user.id, platform="getir")
            db.session.add(intg)

        if restaurant_id:
            intg.getir_restaurant_id = restaurant_id
        if restaurant_name:
            intg.getir_restaurant_name = restaurant_name
        if restaurant_secret_key:
            intg.getir_restaurant_secret_key = restaurant_secret_key
        intg.is_active = True
        db.session.commit()

        if current_app.config.get("GETIR_APP_SECRET_KEY") and restaurant_secret_key:
            try:
                login_response = getir.login(
                    current_app.config.get("GETIR_APP_SECRET_KEY"),
                    restaurant_secret_key,
                    current_app.config.get("GETIR_API_BASE"),
                )
                restaurant_info = getir.restaurant_info_from_login_response(login_response)
                if restaurant_info.get("restaurant_id") and not intg.getir_restaurant_id:
                    intg.getir_restaurant_id = restaurant_info["restaurant_id"]
                if restaurant_info.get("restaurant_name") and not intg.getir_restaurant_name:
                    intg.getir_restaurant_name = restaurant_info["restaurant_name"]
                intg.last_error = None
                db.session.commit()
                flash("✅ Getir Yemek bağlandı! API bilgileri doğrulandı.", "success")
            except Exception as e:
                intg.last_error = str(e)[:300]
                db.session.commit()
                flash(f"⚠️ Bilgiler kaydedildi ama API doğrulanamadı: {e}", "warning")
        else:
            flash("✅ Getir Yemek bilgileri kaydedildi. Webhook'lar bu restoran bilgisiyle eşleşecek.", "success")

        if not current_user.telegram_connected:
            flash("Bildirim alabilmek için Telegram'ı da bağlayın.", "warning")
        return redirect(url_for("dashboard.getir_setup"))

    return render_template("dashboard/getir_setup.html", intg=intg, **_getir_setup_context(intg))


def _find_getir_restaurant_conflict(restaurant_id: str = "", restaurant_secret_key: str = "", current_integration_id: int = None) -> Integration:
    if restaurant_id:
        query = Integration.query.filter(
            Integration.platform == "getir",
            Integration.getir_restaurant_id == str(restaurant_id).strip(),
        )
        if current_integration_id:
            query = query.filter(Integration.id != current_integration_id)
        found = query.first()
        if found:
            return found

    if restaurant_secret_key:
        for intg in Integration.query.filter(Integration.platform == "getir").all():
            if current_integration_id and intg.id == current_integration_id:
                continue
            if intg.getir_restaurant_secret_key and intg.getir_restaurant_secret_key == restaurant_secret_key:
                return intg
    return None


def _getir_setup_context(intg: Integration = None) -> dict:
    return {
        "webhook_urls": _getir_webhook_urls(),
        "getir_api_base": current_app.config.get("GETIR_API_BASE"),
        "go_live_checks": _getir_go_live_checks(intg),
    }


def _getir_go_live_checks(intg: Integration = None) -> list:
    webhook_urls = _getir_webhook_urls()
    has_https = all(str(url).startswith("https://") for url in webhook_urls.values())
    has_webhook_key = bool(current_app.config.get("GETIR_WEBHOOK_API_KEY"))
    has_app_secret = bool(current_app.config.get("GETIR_APP_SECRET_KEY"))
    has_match_key = bool(intg and (intg.getir_restaurant_id or intg._getir_restaurant_secret_key))
    has_sync = bool(intg and intg.last_sync_at)
    has_error = bool(intg and intg.last_error)
    return [
        {"label": "Webhook URL", "state": "ok" if has_https else "warn", "text": "HTTPS adresler hazır" if has_https else "Webhook adreslerini HTTPS olarak paylaşın"},
        {"label": "x-api-key", "state": "ok" if has_webhook_key else "danger", "text": "GETIR_WEBHOOK_API_KEY tanımlı" if has_webhook_key else "Railway GETIR_WEBHOOK_API_KEY eksik"},
        {"label": "Restoran eşleşmesi", "state": "ok" if has_match_key else "warn", "text": "Restoran bilgisi kayıtlı" if has_match_key else "Restoran ID veya secret key henüz girilmedi"},
        {"label": "API doğrulama", "state": "ok" if has_app_secret else "warn", "text": f"Base URL: {current_app.config.get('GETIR_API_BASE')}" if has_app_secret else "GETIR_APP_SECRET_KEY gelince doğrulama açılır"},
        {"label": "Son webhook", "state": "ok" if has_sync else "warn", "text": to_local(intg.last_sync_at).strftime("%d.%m.%Y %H:%M") if has_sync else "Henüz webhook alınmadı"},
        {"label": "Son hata", "state": "danger" if has_error else "ok", "text": intg.last_error if has_error else "Hata yok"},
    ]


def _getir_webhook_urls():
    return {
        "order_created": url_for("webhooks.getir_order_created", _external=True),
        "order_canceled": url_for("webhooks.getir_order_canceled", _external=True),
        "courier_status": url_for("webhooks.getir_courier_status", _external=True),
        "restaurant_status": url_for("webhooks.getir_restaurant_status", _external=True),
    }


@dashboard_bp.route("/entegrasyon/<int:intg_id>/durum", methods=["POST"])
@login_required
def toggle_integration(intg_id):
    intg = Integration.query.filter_by(id=intg_id, user_id=current_user.id).first_or_404()
    if not intg.is_active and not _can_enable_platform(intg):
        flash("Ücretsiz planda aynı anda 1 platform aktif olabilir. Çoklu platform için Pro plana geç.", "warning")
        return redirect(url_for("dashboard.index"))
    intg.is_active = not intg.is_active
    db.session.commit()
    flash(f"Entegrasyon {'aktif' if intg.is_active else 'pasif'} edildi.", "success")
    return redirect(url_for("dashboard.index"))


@dashboard_bp.route("/entegrasyon/<int:intg_id>/sil", methods=["POST"])
@login_required
def delete_integration(intg_id):
    intg = Integration.query.filter_by(id=intg_id, user_id=current_user.id).first_or_404()
    db.session.delete(intg)
    db.session.commit()
    flash("Entegrasyon silindi.", "info")
    return redirect(url_for("dashboard.index"))


@dashboard_bp.route("/entegrasyon/<int:intg_id>/bildirimler", methods=["POST"])
@login_required
def update_notifications(intg_id):
    intg = Integration.query.filter_by(id=intg_id, user_id=current_user.id).first_or_404()
    intg.notify_new_order      = "notify_new_order" in request.form
    intg.notify_status_change  = "notify_status_change" in request.form
    intg.notify_cancel         = "notify_cancel" in request.form
    intg.notify_daily_report   = "notify_daily_report" in request.form
    intg.notify_weekly_report  = "notify_weekly_report" in request.form
    intg.notify_monthly_report = "notify_monthly_report" in request.form
    db.session.commit()
    flash("Bildirim tercihleri güncellendi.", "success")
    return redirect(url_for("dashboard.index"))


# ── Siparişler ──────────────────────────────────────────────────────────────

@dashboard_bp.route("/siparisler")
@login_required
def orders():
    page     = request.args.get("page", 1, type=int)
    platform = request.args.get("platform", "")
    search = request.args.get("q", "").strip()[:80]
    status = request.args.get("durum", "")
    q = Order.query.filter_by(user_id=current_user.id)
    if platform:
        q = q.filter_by(platform=platform)
    if search:
        like = "%" + search.lstrip("#").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        q = q.filter(or_(Order.order_number.ilike(like, escape="\\"), Order.external_id.ilike(like, escape="\\"),
                         Order.customer_note.ilike(like, escape="\\")))
    status_sets = {"tamamlanan": DONE_STATUSES, "iptal": CANCELLED_STATUSES, "iade": REFUNDED_STATUSES}
    if status in status_sets:
        q = q.filter(Order.status.in_(sorted(status_sets[status])))
    else:
        status = ""
    orders_paged = q.order_by(Order.created_at.desc()).paginate(page=page, per_page=30, error_out=False)
    today, days = datetime.now(TURKEY_TZ).date(), []
    for order in orders_paged.items:
        day = _turkey_calendar_date(order.created_at)
        if not days or days[-1]["day"] != day:
            days.append({"day": day, "label": day_label(day, today) if day else "Tarihsiz", "orders": []})
        days[-1]["orders"].append(order)
    return render_template("dashboard/orders.html", orders=orders_paged, platform=platform, days=days,
                           q=search, durum=status)


@dashboard_bp.route("/raporlar/indir.csv")
@login_required
def reports_csv():
    """Seçili rapor aralığındaki siparişleri Excel'de açılan CSV olarak indirir."""
    import csv
    import io
    platform = request.args.get("platform", "").strip()
    start_date, end_date, _label = _report_date_range(request.args.get("period", "daily"),
                                                      request.args.get("date_from", ""), request.args.get("date_to", ""))
    query = Order.query.filter_by(user_id=current_user.id)
    if platform:
        query = query.filter_by(platform=platform)
    rows = _apply_report_date_filter(query, start_date, end_date).order_by(Order.created_at.asc()).all()

    def cell(value):
        """Müşteri notu =, +, -, @ ile başlıyorsa Excel formül sanmasın."""
        text = " ".join(str(value or "").split())
        return "'" + text if text[:1] in ("=", "+", "-", "@") else text

    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(["Tarih", "Saat", "Platform", "Sipariş no", "Durum", "Tutar (TL)", "Ödeme", "Ürünler", "Müşteri notu"])
    for o in rows:
        local = to_local(o.created_at)
        products = ", ".join(f"{p['name']} x{p['quantity']}" for p in _report_products([o], max_items=50))
        writer.writerow([local.strftime("%d.%m.%Y") if local else "", local.strftime("%H:%M") if local else "",
                         platform_label(o.platform), cell(o.order_number or o.external_id), status_label(o.status),
                         f"{float(o.total_price or 0):.2f}".replace(".", ","), cell(o.payment_type),
                         cell(products), cell(o.customer_note)])
    name = f"siparisler-{start_date.isoformat()}_{end_date.isoformat()}.csv"
    return current_app.response_class("\ufeff" + out.getvalue(), mimetype="text/csv",
                                      headers={"Content-Disposition": f'attachment; filename="{name}"',
                                               "Cache-Control": "no-store"})


@dashboard_bp.route("/raporlar")
@login_required
def reports():
    period = request.args.get("period", "daily").strip() or "daily"
    platform = request.args.get("platform", "").strip()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()

    start_date, end_date, period_label = _report_date_range(period, date_from, date_to)
    query = Order.query.filter_by(user_id=current_user.id)
    if platform:
        query = query.filter_by(platform=platform)
    query = _apply_report_date_filter(query, start_date, end_date)
    orders = query.order_by(Order.created_at.desc()).all()
    summary = _build_report_summary(orders)

    return render_template(
        "dashboard/reports.html",
        summary=summary,
        orders=orders[:50],
        filters={
            "period": period,
            "platform": platform,
            "date_from": start_date.isoformat(),
            "date_to": end_date.isoformat(),
        },
        period_label=period_label,
    )


@dashboard_bp.route("/istatistikler")
@login_required
def analytics():
    period = request.args.get("period", "30").strip() or "30"
    platform = request.args.get("platform", "").strip()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()

    start_date, end_date, period_label = _analytics_date_range(period, date_from, date_to)
    query = Order.query.filter_by(user_id=current_user.id)
    if platform:
        query = query.filter_by(platform=platform)
    query = _apply_report_date_filter(query, start_date, end_date)
    orders = query.order_by(Order.created_at.desc()).all()
    # Adisyo siparişleri günlük rapor modelinde tutulur; istatistikler için
    # aynı ortak sipariş biçimine dönüştürülür.
    summary = _build_analytics_summary(orders, start_date, end_date)
    previous_start, previous_end = _previous_calendar_week(end_date)
    current_week_start = end_date - timedelta(days=end_date.weekday())
    current_week_query = Order.query.filter_by(user_id=current_user.id)
    if platform:
        current_week_query = current_week_query.filter_by(platform=platform)
    current_week_query = _apply_report_date_filter(current_week_query, current_week_start, end_date)
    current_week_orders = current_week_query.all()
    current_week = _build_previous_week_summary(
        current_week_orders,
        current_week_start,
        week_end=end_date,
    )
    previous_query = Order.query.filter_by(user_id=current_user.id)
    if platform:
        previous_query = previous_query.filter_by(platform=platform)
    previous_query = _apply_report_date_filter(previous_query, previous_start, previous_end)
    previous_orders = previous_query.all()
    previous_week = _build_previous_week_summary(previous_orders, previous_start)
    week_comparison = _build_week_comparison(current_week, previous_week)

    return render_template(
        "dashboard/analytics.html",
        summary=summary,
        current_week=current_week,
        previous_week=previous_week,
        week_comparison=week_comparison,
        filters={
            "period": period,
            "platform": platform,
            "date_from": start_date.isoformat(),
            "date_to": end_date.isoformat(),
        },
        period_label=period_label,
    )


@dashboard_bp.route("/abonelik")
@login_required
def subscription():
    integrations = Integration.query.filter_by(user_id=current_user.id).all()
    active_integrations = [i for i in integrations if i.is_active]
    now = datetime.utcnow()
    pro_days_left = None
    if current_user.pro_expires_at:
        pro_days_left = max(0, (current_user.pro_expires_at.date() - now.date()).days)
    return render_template(
        "dashboard/subscription.html",
        integrations=integrations,
        active_integrations=active_integrations,
        pro_days_left=pro_days_left,
        payment_returned=request.args.get("payment_returned") == "1",
        current_period=_current_pro_period(current_user),
        usage=_trial_usage(),
    )


def _trial_usage():
    """Abonelik sayfasında denemedeki kullanıcıya kendi kullanımını gösterir."""
    if current_user.is_demo or not current_user.is_trial_active:
        return None
    import lifecycle
    summary = lifecycle.usage_summary(current_user)
    summary["end_lines"] = lifecycle.trial_end_lines(summary)
    return summary if (summary["orders"] or summary["platforms"]) else None


def _current_pro_period(user):
    """Ödenmiş Pro'nun son paketi (monthly | yearly); deneme veya ödeme yoksa None."""
    from models import Payment
    if getattr(user, "is_trial_active", False) or not getattr(user, "is_pro_active", False):
        return None
    last = (Payment.query.filter_by(user_id=user.id, status="success")
            .order_by(Payment.id.desc()).first())
    return (last.period or "monthly") if last else None


@dashboard_bp.route("/siparis/<int:order_id>")
@login_required
def order_detail(order_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user.id).first_or_404()
    detail = _order_detail_context(order)
    migros_actions = _migros_order_actions(order, detail)
    migros_intg = Integration.query.filter_by(user_id=current_user.id, platform="migros", is_active=True).first() if order.platform == "migros" else None
    getir_actions = _getir_order_actions(order, detail)
    yemeksepeti_actions = _yemeksepeti_order_actions(order, detail)
    trendyolgo_actions = _tgo_order_actions(order, detail)
    return render_template(
        "dashboard/order_detail.html",
        loyalty_receipt=_loyalty_receipt(order),
        order=order,
        order_created_local=_order_local_datetime(order),
        detail=detail,
        migros_actions=migros_actions,
        migros_cancel_reasons=_migros_cancel_reasons(migros_intg) if migros_actions else [],
        getir_actions=getir_actions,
        yemeksepeti_actions=yemeksepeti_actions,
        ys_reject_reasons=ys.REJECT_REASONS,
        trendyolgo_actions=trendyolgo_actions,
        receipt_width=current_user.receipt_width if current_user.receipt_width in {value for value, _ in RECEIPT_WIDTH_OPTIONS} else "80mm",
    )


def _loyalty_receipt(order: Order):
    """Damga kartında paket QR'ı açıksa fişin altına basılacak bilgi; değilse None."""
    import loyalty
    from routes.loyalty import order_claim_url
    program = loyalty.get_program(current_user)
    if not program or loyalty.order_claim_problem(program, order):
        return None
    return {"url": order_claim_url(program, order), "program": program}


@dashboard_bp.route("/maliyetler", methods=["GET", "POST"])
@login_required
def product_costs():
    """Satılan ürün bazında birim maliyet ve karlılık görünümü."""
    if request.method == "POST":
        if request.form.get("form_type") == "commission":
            platform = request.form.get("commission_platform", "").strip()[:30]
            try:
                percentage = parse_amount(request.form.get("commission_percentage", "0"), 0, 100)
            except ValueError:
                flash("Komisyon oranı 0 ile 100 arasında olmalı.", "danger")
                return _cost_input_redirect()
            row = PlatformCommission.query.filter_by(user_id=current_user.id, platform=platform).first()
            if not row:
                row = PlatformCommission(user_id=current_user.id, platform=platform)
                db.session.add(row)
            row.percentage = percentage
            db.session.commit()
            flash("Platform komisyonu kaydedildi.", "success")
            return _cost_input_redirect()
        if request.form.get("form_type") == "expense":
            try:
                amount = parse_amount(request.form.get("expense_amount", "0"), 0, 10000000)
            except ValueError:
                flash("Geçerli bir gider tutarı girin.", "danger")
                return _cost_input_redirect()
            existing = PlatformExpense.query.filter_by(user_id=current_user.id,
                platform=request.form.get("expense_platform", "genel")[:30],
                name=request.form.get("expense_name", "Diğer gider").strip()[:120] or "Diğer gider").first()
            if existing:
                existing.amount = amount
                existing.expense_type = request.form.get("expense_type", "fixed") if request.form.get("expense_type") in ("fixed", "per_order") else "fixed"
            else:
                db.session.add(PlatformExpense(user_id=current_user.id,
                    platform=request.form.get("expense_platform", "genel")[:30],
                    name=request.form.get("expense_name", "Diğer gider").strip()[:120] or "Diğer gider",
                    amount=amount, expense_type=request.form.get("expense_type", "fixed") if request.form.get("expense_type") in ("fixed", "per_order") else "fixed",
                    day_from=datetime.utcnow().date(), day_to=datetime.utcnow().date()))
            db.session.commit()
            flash("Platform gideri kaydedildi.", "success")
            return _cost_input_redirect()
        if request.form.get("form_type") == "advertising":
            raw_start = request.form.get("advertising_day_from", "").strip() or request.form.get("advertising_day", "").strip()
            raw_end = request.form.get("advertising_day_to", "").strip() or raw_start
            try:
                advertising_start = datetime.strptime(raw_start, "%Y-%m-%d").date()
                advertising_end = datetime.strptime(raw_end, "%Y-%m-%d").date()
                amount = parse_amount(request.form.get("advertising_amount", "0"))
                if advertising_end < advertising_start or (advertising_end - advertising_start).days > 730:
                    raise ValueError
                if not 0 <= amount <= 10000000:
                    raise ValueError
            except (TypeError, ValueError):
                flash("Geçerli bir tarih aralığı ve reklam gideri tutarı girin. Aralık en fazla 731 gün olabilir.", "danger")
                return _cost_input_redirect()
            try:
                day = advertising_start
                while day <= advertising_end:
                    expense = DailyAdvertisingExpense.query.filter_by(
                        user_id=current_user.id, day=day
                    ).first()
                    if not expense:
                        expense = DailyAdvertisingExpense(user_id=current_user.id, day=day)
                        db.session.add(expense)
                    expense.amount = amount
                    day += timedelta(days=1)
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
                current_app.logger.exception("Günlük reklam gideri kaydedilemedi user_id=%s", current_user.id)
                flash("Reklam gideri kaydedilemedi. Lütfen tekrar deneyin.", "danger")
                return _cost_input_redirect()
            day_count = (advertising_end - advertising_start).days + 1
            flash(f"{day_count} gün için günlük reklam gideri kaydedildi.", "success")
            return _cost_input_redirect()
        key = request.form.get("product_key", "").strip()
        platform = request.form.get("platform", "").strip()[:30]
        name = request.form.get("product_name", "Ürün").strip()[:180]
        try:
            cost = parse_amount(request.form.get("unit_cost", "0"), 0, 1000000)
        except ValueError:
            flash("Geçerli bir maliyet girin.", "danger")
            return redirect(url_for("dashboard.product_costs"))
        # Maliyet ürün adina aittir; platformdan bagimsiz ortak kayit tutulur.
        normalized_name = " ".join(name.casefold().split())
        matching = ProductCost.query.filter_by(user_id=current_user.id).all()
        row = next((r for r in matching if " ".join((r.product_name or "").casefold().split()) == normalized_name), None)
        if not row:
            row = ProductCost(user_id=current_user.id, platform="all", product_key=normalized_name, product_name=name)
            db.session.add(row)
        row.platform, row.product_key = "all", normalized_name
        row.product_name, row.unit_cost = name, cost
        for other in matching:
            if other is not row and " ".join((other.product_name or "").casefold().split()) == normalized_name:
                other.unit_cost = cost
                db.session.delete(other)
        db.session.commit()
        flash("Ürün maliyeti kaydedildi.", "success")
        return redirect(url_for("dashboard.product_costs", days=request.form.get("days", "30")))

    days = request.args.get("days", "30", type=int)
    days = days if days in (1, 7, 30, 90, 365) else 30
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    today_local = datetime.now(TURKEY_TZ).date()
    start_day = _parse_date_value(start_date)
    end_day = _parse_date_value(end_date)
    if start_day or end_day:
        # Yalnız bir tarih seçildiyse: başlangıç → bugüne kadar, bitiş → o günle biten 30 gün.
        end_day = end_day or max(start_day, today_local)
        start_day = start_day or end_day - timedelta(days=29)
        if end_day < start_day:
            start_day, end_day = end_day, start_day
        start_date, end_date = start_day.isoformat(), end_day.isoformat()
    else:
        start_date, end_date = "", ""
        end_day = today_local - timedelta(days=1) if days == 1 else today_local
        start_day = end_day if days == 1 else today_local - timedelta(days=days - 1)
    since, until = _utc_day_bounds(start_day, end_day)
    selected_platforms = [value.strip() for value in request.args.getlist("platform") if value.strip()]
    platform_filter = set(selected_platforms)
    search = request.args.get("q", "").strip().casefold()
    rows = ProductCost.query.filter_by(user_id=current_user.id).all()
    costs = {" ".join((r.product_name or "").casefold().split()): r for r in rows}
    aliases = _product_aliases(current_user.id)
    period_orders = Order.query.filter(Order.user_id == current_user.id, Order.created_at >= since, Order.created_at < until).all()
    if platform_filter:
        period_orders = [o for o in period_orders if o.platform in platform_filter]
    products = {}
    for order in period_orders:
        if platform_filter and order.platform not in platform_filter:
            continue
        # Karlılıkta teslim edilen siparişler dahil, yalnızca iptal/iade hariçtir.
        if _is_cancelled_order(order) or _is_refunded_order(order):
            continue
        data = _parse_raw_json(order.raw_json)
        for item in _cost_product_lines(order.platform, data, aliases):
            key = (order.platform, item["key"])
            row = products.setdefault(key, {"platform": order.platform, "key": item["key"], "name": item["name"], "quantity": 0.0, "revenue": 0.0})
            row["quantity"] += item["quantity"]
            row["revenue"] += item["revenue"]
    for row in products.values():
        saved = costs.get(" ".join(row["name"].casefold().split()))
        row["cost"] = saved.unit_cost if saved else None
        row["total_cost"] = row["quantity"] * row["cost"] if row["cost"] is not None else None
        row["profit"] = row["revenue"] - row["total_cost"] if row["total_cost"] is not None else None
        row["margin"] = row["profit"] / row["revenue"] * 100 if row["profit"] is not None and row["revenue"] else None
        row["avg_price"] = row["revenue"] / row["quantity"] if row["quantity"] else 0
        row["category"] = _cost_product_category(row["name"])
    category_order = {"Yiyecekler": 0, "İçecekler": 1, "Tatlılar": 2, "Paketleme / Ekstra": 3, "Diğer": 4}
    product_rows = sorted(products.values(), key=lambda r: (-r["revenue"], r["name"]))
    if search:
        product_rows = [r for r in product_rows if search in r["name"].casefold()]
    all_expenses = PlatformExpense.query.filter_by(user_id=current_user.id).all()
    expenses = [e for e in all_expenses if not platform_filter or e.platform in platform_filter or e.platform == "genel"]
    order_counts = {}
    for order in period_orders:
        if (not platform_filter or order.platform in platform_filter) and not _is_cancelled_order(order) and not _is_refunded_order(order):
            order_counts[order.platform] = order_counts.get(order.platform, 0) + 1
    order_counts["genel"] = sum(order_counts.values())
    other_expense_total = sum(
        e.amount * order_counts.get(e.platform, 0) if e.expense_type == "per_order" else e.amount
        for e in expenses
    )
    period_end_date = end_day
    month_start = start_day.replace(day=1)
    last_month_start = period_end_date.replace(day=1)
    monthly_expenses = MonthlyExpense.query.filter(
        MonthlyExpense.user_id == current_user.id,
        MonthlyExpense.month >= month_start,
        MonthlyExpense.month <= last_month_start,
    ).order_by(MonthlyExpense.month.desc(), MonthlyExpense.name.asc()).all()
    monthly_expense_total = 0.0
    monthly_daily_allocations = {}
    for expense in monthly_expenses:
        month_days = monthrange(expense.month.year, expense.month.month)[1]
        month_end = expense.month + timedelta(days=month_days)
        overlap_start = max(start_day, expense.month)
        # The daily table is inclusive of period_end_date, so the monthly
        # total must count that final calendar day as well.
        overlap_end = min(period_end_date + timedelta(days=1), month_end)
        overlap_days = max(0, (overlap_end - overlap_start).days)
        daily_amount = expense.amount / month_days
        monthly_expense_total += daily_amount * overlap_days
        monthly_daily_allocations.setdefault(expense.month, []).append((expense.name, daily_amount))
    commissions = {r.platform: r.percentage for r in PlatformCommission.query.filter_by(user_id=current_user.id).all()}
    commission_total = sum(r["revenue"] * commissions.get(r["platform"], 0) / 100 for r in products.values())
    revenue_total = sum(r["revenue"] for r in products.values())
    cost_total = sum(r["total_cost"] or 0 for r in products.values())
    # Günlük özet: iptal/iade siparişleri hariç, ürün maliyeti ve platform kesintileri dahil.
    daily = {}
    for order in period_orders:
        if platform_filter and order.platform not in platform_filter:
            continue
        if _is_cancelled_order(order) or _is_refunded_order(order):
            continue
        day = _turkey_calendar_date(order.created_at)
        row = daily.setdefault(day, {"date": day, "orders": 0, "platform_orders": {}, "platform_revenue": {}, "products": {}, "revenue": 0.0, "cost": 0.0, "commission": 0.0, "expense": 0.0, "other_expense": 0.0, "other_expense_details": [], "advertising_expense": 0.0, "advertising_expense_details": [], "monthly_expense": 0.0, "monthly_expense_details": []})
        row["orders"] += 1
        row["platform_orders"][order.platform] = row["platform_orders"].get(order.platform, 0) + 1
        data = _parse_raw_json(order.raw_json)
        for item in _cost_product_lines(order.platform, data, aliases):
            row["revenue"] += item["revenue"]
            row["platform_revenue"][order.platform] = row["platform_revenue"].get(order.platform, 0.0) + item["revenue"]
            saved = costs.get(" ".join(item["name"].casefold().split()))
            if saved:
                row["cost"] += item["quantity"] * saved.unit_cost
            product_key = " ".join(item["name"].casefold().split())
            product = row["products"].setdefault(product_key, {"name": item["name"], "quantity": 0.0, "revenue": 0.0, "cost": 0.0})
            product["quantity"] += item["quantity"]
            product["revenue"] += item["revenue"]
            if saved:
                product["cost"] += item["quantity"] * saved.unit_cost
    for order, amount in claim_refunds(
            [o for o in period_orders if not _is_cancelled_order(o) and not _is_refunded_order(o)],
            [o for o in period_orders if _is_refunded_order(o)]):
        row = daily.get(_turkey_calendar_date(order.created_at))
        if row:
            row["revenue"] -= amount
            row["platform_revenue"][order.platform] = row["platform_revenue"].get(order.platform, 0.0) - amount
    try:
        advertising_expenses = (DailyAdvertisingExpense.query
                                .filter(DailyAdvertisingExpense.user_id == current_user.id,
                                        DailyAdvertisingExpense.day >= start_day,
                                        DailyAdvertisingExpense.day <= end_day)
                                .order_by(DailyAdvertisingExpense.day.desc()).all())
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Günlük reklam giderleri okunamadı user_id=%s", current_user.id)
        advertising_expenses = []
        flash("Reklam giderleri şu an okunamadı. Sayfa diğer bilgilerle açıldı.", "warning")
    advertising_total = sum(expense.amount for expense in advertising_expenses)
    for expense in advertising_expenses:
        row = daily.setdefault(expense.day, {"date": expense.day, "orders": 0,
                                             "platform_orders": {}, "platform_revenue": {},
                                             "products": {}, "revenue": 0.0, "cost": 0.0,
                                             "commission": 0.0, "expense": 0.0,
                                             "other_expense": 0.0, "other_expense_details": [],
                                             "advertising_expense": 0.0, "advertising_expense_details": [],
                                             "monthly_expense": 0.0, "monthly_expense_details": []})
        row["advertising_expense"] += expense.amount
        row["advertising_expense_details"].append({"name": "Günlük reklam", "amount": expense.amount})
    for row in daily.values():
        row.setdefault("other_expense", 0.0)
        row.setdefault("other_expense_details", [])
        row.setdefault("advertising_expense_details", [])
        row.setdefault("monthly_expense", 0.0)
        row.setdefault("monthly_expense_details", [])
    for expense_month, allocations in monthly_daily_allocations.items():
        month_days = monthrange(expense_month.year, expense_month.month)[1]
        first_day = max(start_day, expense_month)
        last_day = min(period_end_date, expense_month + timedelta(days=month_days - 1))
        day = first_day
        while day <= last_day:
            daily.setdefault(day, {"date": day, "orders": 0, "platform_orders": {},
                                    "platform_revenue": {}, "products": {}, "revenue": 0.0,
                                    "cost": 0.0, "commission": 0.0, "expense": 0.0,
                                    "other_expense": 0.0, "other_expense_details": [],
                                    "advertising_expense": 0.0, "advertising_expense_details": [],
                                    "monthly_expense": 0.0, "monthly_expense_details": []})
            day += timedelta(days=1)
        rows_in_month = [row for row in daily.values()
                         if row["date"].year == expense_month.year and row["date"].month == expense_month.month]
        for row in rows_in_month:
            for _name, daily_amount in allocations:
                row["monthly_expense"] += daily_amount
                row["monthly_expense_details"].append({"name": _name, "amount": daily_amount})
    # Komisyonu günlük/platform cirosu tamamlandıktan sonra bir kez hesapla.
    for row in daily.values():
        row.setdefault("advertising_expense", 0.0)
        row["commission"] = sum(
            revenue * commissions.get(platform, 0) / 100
            for platform, revenue in row["platform_revenue"].items()
        )
    for expense in expenses:
        if expense.expense_type == "per_order":
            for row in daily.values():
                count = row["orders"] if expense.platform == "genel" else row["platform_orders"].get(expense.platform, 0)
                allocated = expense.amount * count
                row["other_expense"] += allocated
                if allocated:
                    row["other_expense_details"].append({
                        "name": expense.name,
                        "amount": allocated,
                        "description": f"{count} sipariş x {expense.amount:.2f} TL",
                    })
    if daily:
        for expense in expenses:
            if expense.expense_type == "per_order":
                continue
            matching_rows = [
                row for row in daily.values()
                if expense.platform == "genel" or row["platform_revenue"].get(expense.platform, 0) > 0
            ]
            matching_revenue = sum(
                row["revenue"] if expense.platform == "genel" else row["platform_revenue"].get(expense.platform, 0)
                for row in matching_rows
            )
            for row in matching_rows:
                if matching_revenue:
                    base = row["revenue"] if expense.platform == "genel" else row["platform_revenue"].get(expense.platform, 0)
                    allocated = expense.amount * base / matching_revenue
                else:
                    allocated = expense.amount / len(matching_rows) if matching_rows else 0.0
                row["other_expense"] += allocated
                if allocated:
                    row["other_expense_details"].append({
                        "name": expense.name,
                        "amount": allocated,
                        "description": "Ciro oranına göre dağıtıldı",
                    })
    expense_total = other_expense_total + monthly_expense_total + advertising_total
    daily_rows = sorted(daily.values(), key=lambda row: row["date"], reverse=True)
    for row in daily_rows:
        # Keep the displayed expense columns and profit calculation in sync.
        row["expense"] = row["other_expense"] + row["advertising_expense"] + row["monthly_expense"]
        row["profit"] = row["revenue"] - row["cost"] - row["commission"] - row["expense"]
        general_expenses = row["advertising_expense"] + row["monthly_expense"]
        row["estimated_profit"] = row["profit"] + general_expenses
        row["margin"] = row["profit"] / row["revenue"] * 100 if row["revenue"] else 0
        row["estimated_margin"] = row["estimated_profit"] / row["revenue"] * 100 if row["revenue"] else 0
        row["products"] = sorted(
            ({**product, "profit": product["revenue"] - product["cost"]} for product in row["products"].values()),
            key=lambda product: (-product["revenue"], product["name"]),
        )
    totals = {key: sum(row[key] for row in daily_rows)
              for key in ("orders", "revenue", "cost", "commission", "other_expense", "advertising_expense",
                          "monthly_expense", "expense", "estimated_profit", "profit")}
    totals["days"] = len(daily_rows)
    totals["margin"] = totals["profit"] / totals["revenue"] * 100 if totals["revenue"] else 0
    totals["estimated_margin"] = totals["estimated_profit"] / totals["revenue"] * 100 if totals["revenue"] else 0
    totals["avg_order"] = totals["revenue"] / totals["orders"] if totals["orders"] else 0
    totals["avg_daily_profit"] = totals["profit"] / totals["days"] if totals["days"] else 0
    totals["avg_daily_revenue"] = totals["revenue"] / totals["days"] if totals["days"] else 0
    return render_template("dashboard/product_costs.html", products=product_rows, days=days, totals=totals,
                           platform_label=platform_label, expenses=expenses, expense_total=expense_total,
                           commissions=commissions, commission_total=commission_total, order_counts=order_counts,
                           revenue_total=revenue_total, cost_total=cost_total,
                           profit_total=revenue_total - cost_total - expense_total - commission_total,
                           selected_platforms=selected_platforms, search=search, daily_rows=daily_rows,
                           start_date=start_date, end_date=end_date,
                           advertising_expenses=advertising_expenses,
                           advertising_total=advertising_total,
                           monthly_expenses=monthly_expenses,
                           monthly_expense_total=monthly_expense_total,
                           today=datetime.now(TURKEY_TZ).date().isoformat())


@dashboard_bp.route("/menu-analizi")
@login_required
def menu_analysis():
    """Menü mühendisliği (ürün sınıfları) ve günlük hazırlık tahmini."""
    import menu_insights
    import profit_report
    today = datetime.now(TURKEY_TZ).date()
    days = request.args.get("gun", 30, type=int)
    if days not in (7, 14, 30, 60, 90):
        days = 30
    end_day = today - timedelta(days=1)
    start_day = end_day - timedelta(days=days - 1)
    target = request.args.get("hedef", "bugun")
    target_day = today + timedelta(days=1) if target == "yarin" else today
    allowed = _is_pro_user() or _can_use_multi_platform()
    eng = menu_insights.engineering(current_user.id, start_day, end_day) if allowed else None
    fc = menu_insights.forecast(current_user.id, target_day) if allowed else None
    return render_template("dashboard/menu_analysis.html", eng=eng, fc=fc, days=days, target=target,
                           allowed=allowed, tl=profit_report.tl)


@dashboard_bp.route("/kar-karnesi", methods=["GET", "POST"])
@login_required
def profit_card():
    """Haftalık Kâr Karnesi: haftanın ciro, komisyon, maliyet ve ürün bazlı kârı."""
    import profit_report
    today = datetime.now(TURKEY_TZ).date()
    this_monday = today - timedelta(days=today.weekday())
    raw = (request.values.get("hafta") or "").strip()
    try:
        start_day = datetime.strptime(raw, "%Y-%m-%d").date() if raw else this_monday - timedelta(days=7)
    except ValueError:
        start_day = this_monday - timedelta(days=7)
    if not 2015 <= start_day.year <= 2100:
        start_day = this_monday - timedelta(days=7)
    start_day = start_day - timedelta(days=start_day.weekday())
    if start_day > this_monday:
        start_day = this_monday
    end_day = min(start_day + timedelta(days=6), today)

    if request.method == "POST":
        import monitoring
        if not current_user.telegram_chat_id:
            flash("Karneyi göndermek için önce Telegram'ı bağla.", "warning")
        elif monitoring.send_profit_card(current_user, start_day, end_day, force=True):
            flash("Kâr karnesi Telegram'a gönderildi.", "success")
        else:
            flash("Karne gönderilemedi. Telegram bağlantını kontrol et.", "danger")
        return redirect(url_for("dashboard.profit_card", hafta=start_day.isoformat()))

    report = profit_report.compute_with_previous(current_user.id, start_day, end_day)
    weeks = []
    for i in range(0, 9):
        monday = this_monday - timedelta(days=7 * i)
        label = "Bu hafta" if i == 0 else ("Geçen hafta" if i == 1 else
                f"{monday.strftime('%d.%m')}–{(monday + timedelta(days=6)).strftime('%d.%m')}")
        weeks.append({"value": monday.isoformat(), "label": label})
    return render_template("dashboard/profit_card.html", report=report, weeks=weeks,
                           selected_week=start_day.isoformat(), tl=profit_report.tl,
                           show_details=_is_pro_user() or _can_use_multi_platform(),
                           partial_week=end_day < start_day + timedelta(days=6))


@dashboard_bp.route("/aylik-giderler", methods=["GET", "POST"])
@login_required
def monthly_expenses():
    """Kira, personel ve benzeri ay bazlı sabit giderleri yönetir."""
    if request.method == "POST":
        raw_month = request.form.get("expense_month", "").strip()
        name = request.form.get("expense_name", "").strip()[:120]
        expense_id = request.form.get("expense_id", "").strip()
        try:
            month = datetime.strptime(raw_month, "%Y-%m").date().replace(day=1)
            amount = parse_amount(request.form.get("expense_amount", "0"))
            if not name or not 0 <= amount <= 100000000:
                raise ValueError
        except (TypeError, ValueError):
            flash("Geçerli bir ay, gider adı ve tutar girin.", "danger")
            return redirect(url_for("dashboard.monthly_expenses"))
        try:
            expense = None
            if expense_id.isdigit():
                expense = MonthlyExpense.query.filter_by(
                    id=int(expense_id), user_id=current_user.id
                ).first()
                if not expense:
                    flash("Aylık gider kaydı bulunamadı.", "danger")
                    return redirect(url_for("dashboard.monthly_expenses"))
            if not expense:
                expense = MonthlyExpense.query.filter_by(
                    user_id=current_user.id, month=month, name=name
                ).first()
            if not expense:
                expense = MonthlyExpense(user_id=current_user.id, month=month, name=name)
                db.session.add(expense)
            expense.month = month
            expense.name = name
            expense.amount = amount
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception("Aylık gider kaydedilemedi user_id=%s", current_user.id)
            flash("Aylık gider kaydedilemedi. Lütfen tekrar deneyin.", "danger")
            return redirect(url_for("dashboard.monthly_expenses"))
        flash("Aylık gider kaydedildi.", "success")
        return redirect(url_for("dashboard.monthly_expenses", month=raw_month))

    today = datetime.now(TURKEY_TZ).date()
    selected_month = request.args.get("month", today.strftime("%Y-%m"))
    try:
        selected_month_date = datetime.strptime(selected_month, "%Y-%m").date().replace(day=1)
    except ValueError:
        selected_month = today.strftime("%Y-%m")
        selected_month_date = today.replace(day=1)
    editing_expense = None
    edit_id = request.args.get("edit_id", "").strip()
    if edit_id.isdigit():
        editing_expense = MonthlyExpense.query.filter_by(
            id=int(edit_id), user_id=current_user.id
        ).first()
        if editing_expense:
            selected_month = editing_expense.month.strftime("%Y-%m")
            selected_month_date = editing_expense.month
    expenses = MonthlyExpense.query.filter_by(
        user_id=current_user.id, month=selected_month_date
    ).order_by(MonthlyExpense.name.asc()).all()
    return render_template("dashboard/monthly_expenses.html", expenses=expenses,
                           selected_month=selected_month,
                           monthly_total=sum(expense.amount for expense in expenses),
                           editing_expense=editing_expense)


@dashboard_bp.route("/aylik-giderler/<int:expense_id>/sil", methods=["POST"])
@login_required
def delete_monthly_expense(expense_id):
    expense = MonthlyExpense.query.filter_by(id=expense_id, user_id=current_user.id).first_or_404()
    month = expense.month.strftime("%Y-%m")
    try:
        db.session.delete(expense)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Aylık gider silinemedi user_id=%s expense_id=%s", current_user.id, expense_id)
        flash("Aylık gider silinemedi. Lütfen tekrar deneyin.", "danger")
        return redirect(url_for("dashboard.monthly_expenses", month=month))
    flash("Aylık gider silindi.", "success")
    return redirect(url_for("dashboard.monthly_expenses", month=month))


@dashboard_bp.route("/maliyet-girisi", methods=["GET", "POST"])
@login_required
def product_cost_entry():
    """Eksik ürün maliyetlerini tek ekrandan toplu kaydetme."""
    if request.method == "POST":
        names = request.form.getlist("product_name")
        saved = 0
        existing = ProductCost.query.filter_by(user_id=current_user.id).all()
        by_name = {" ".join((row.product_name or "").casefold().split()): row for row in existing}
        for index, name in enumerate(names):
            name = name.strip()[:180]
            raw = request.form.get(f"unit_cost_{index}", "").strip()
            if not name or not raw:
                continue
            try:
                amount = parse_amount(raw, 0, 1000000)
            except ValueError:
                continue
            key = " ".join(name.casefold().split())
            row = by_name.get(key)
            if not row:
                row = ProductCost(user_id=current_user.id, platform="all", product_key=key, product_name=name)
                db.session.add(row)
                by_name[key] = row
            row.platform, row.product_key, row.product_name, row.unit_cost = "all", key, name, amount
            saved += 1
        db.session.commit()
        flash(f"{saved} ürün maliyeti kaydedildi.", "success")
        return redirect(url_for("dashboard.product_cost_entry"))

    since = datetime.utcnow() - timedelta(days=365)
    names = {}
    aliases = _product_aliases(current_user.id)
    for order in Order.query.filter(Order.user_id == current_user.id, Order.created_at >= since).all():
        if _is_cancelled_order(order) or _is_refunded_order(order):
            continue
        for item in _cost_product_lines(order.platform, _parse_raw_json(order.raw_json), aliases):
            names.setdefault(_norm_product(item["name"]), " ".join(item["name"].split()))
    existing = ProductCost.query.filter_by(user_id=current_user.id).all()
    cost_names = {" ".join((row.product_name or "").casefold().split()) for row in existing}
    missing = sorted((name for key, name in names.items() if key not in cost_names), key=str.casefold)
    expense_since = datetime.utcnow() - timedelta(days=30)
    platform_expenses = PlatformExpense.query.filter_by(user_id=current_user.id).order_by(PlatformExpense.platform, PlatformExpense.name).all()
    order_counts = {}
    for order in Order.query.filter(Order.user_id == current_user.id, Order.created_at >= expense_since).all():
        if not _is_cancelled_order(order) and not _is_refunded_order(order):
            order_counts[order.platform] = order_counts.get(order.platform, 0) + 1
    order_counts["genel"] = sum(order_counts.values())
    advertising_page = request.args.get("advertising_page", 1, type=int)
    advertising_expenses = (DailyAdvertisingExpense.query
                            .filter_by(user_id=current_user.id)
                            .order_by(DailyAdvertisingExpense.day.desc())
                            .paginate(page=advertising_page, per_page=15, error_out=False))
    commissions = {row.platform: row.percentage for row in PlatformCommission.query.filter_by(user_id=current_user.id).all()}
    suggestions = cost_suggestions(missing, existing)
    saved_costs = sorted(existing, key=lambda r: (r.product_name or "").casefold())
    return render_template("dashboard/product_cost_entry.html", products=missing, suggestions=suggestions,
                           saved_costs=saved_costs,
                           platform_expenses=platform_expenses, order_counts=order_counts,
                           advertising_expenses=advertising_expenses, commissions=commissions,
                           today=datetime.now(TURKEY_TZ).date().isoformat())


@dashboard_bp.route("/maliyet-girisi/kayitli", methods=["POST"])
@login_required
def saved_costs_update():
    """Daha önce girilmiş ürün maliyetlerini düzeltme veya silme."""
    rows = {row.id: row for row in ProductCost.query.filter_by(user_id=current_user.id).all()}
    delete_id = request.form.get("delete_id", type=int)
    if delete_id:
        row = rows.get(delete_id)
        if row:
            name = row.product_name
            db.session.delete(row)
            db.session.commit()
            flash(f"“{name}” maliyeti silindi; ürün yeniden eksik maliyet listesine düşer.", "success")
        return redirect(url_for("dashboard.product_cost_entry") + "#kayitli-maliyetler")
    changed, invalid = 0, 0
    for row_id, row in rows.items():
        raw = request.form.get(f"saved_cost_{row_id}")
        if raw is None:
            continue
        raw = raw.strip()
        if not raw:
            continue
        try:
            amount = parse_amount(raw, 0, 1000000)
        except ValueError:
            invalid += 1
            continue
        if abs((row.unit_cost or 0) - amount) > 0.0001:
            row.unit_cost = amount
            changed += 1
    db.session.commit()
    if invalid:
        flash(f"{invalid} değer geçersiz olduğu için atlandı.", "warning")
    flash(f"{changed} ürün maliyeti güncellendi." if changed else "Değişiklik yapılmadı.", "success" if changed else "info")
    return redirect(url_for("dashboard.product_cost_entry") + "#kayitli-maliyetler")


def alias_suggestions(names: list, loose_volume: bool = False) -> list:
    """Aynı ürün olabilecek ad gruplarını önerir (boy ve sıcak/buzlu farkı olanları ayırır).
    loose_volume: '(420 Ml)' gibi hacim yalnız bir tarafta yazılıysa engel sayılmaz (platformlar arası)."""
    from difflib import SequenceMatcher
    info = []
    for name in names:
        tokens = _cost_tokens(name)
        if not tokens:
            continue
        size = frozenset(t for t in tokens if t in _COST_SIZE)
        m = re.search(r"(\d+)\s*(ml|cl|lt|l|gr|g|kg|oz)\b", (name or "").casefold())
        weight = (m.group(1) + m.group(2)) if (m and loose_volume) else bool(m)
        core = [t for t in tokens if t not in _COST_SIZE]
        info.append({"name": name, "ice": "ice" in tokens, "size": size, "weight": weight,
                     "set": frozenset(core), "joined": "".join(sorted(core)), "flat": "".join(core)})
    parent = list(range(len(info)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, a in enumerate(info):
        for j in range(i + 1, len(info)):
            b = info[j]
            # Gevşek modda yalnız hacim (ml/cl) tek tarafta yazılıysa engel değil; gramaj (paket ürün) her zaman ayırır.
            one_sided = loose_volume and (not a["weight"] or not b["weight"])
            mass = any(isinstance(w, str) and re.search(r"(g|gr|kg)$", w) for w in (a["weight"], b["weight"]))
            weight_clash = (a["weight"] != b["weight"]) and not (one_sided and not mass)
            if (a["ice"] != b["ice"] or a["size"] != b["size"] or weight_clash
                    or not a["set"] or not b["set"]):
                continue
            same = a["set"] == b["set"] or a["flat"] == b["flat"] or a["joined"] == b["joined"]
            if not same:
                # Yalnız yazım farkı (karamel/caramel, mangolia/magnolia) eşleşir; farklı aroma/çeşit eşleşmez.
                only_a, only_b = sorted(a["set"] - b["set"]), sorted(b["set"] - a["set"])
                same = (len(only_a) == len(only_b) == 1 and len(a["set"]) <= 4
                        and SequenceMatcher(None, only_a[0], only_b[0]).ratio() >= 0.8)
            if same:
                parent[find(i)] = find(j)
    groups = {}
    for i, a in enumerate(info):
        groups.setdefault(find(i), []).append(a["name"])
    return sorted([sorted(g, key=str.casefold) for g in groups.values() if len(g) > 1], key=lambda g: g[0].casefold())


def _merge_product_names(user_id, selected, canonical=None):
    """Seçilen adları tek ana ürün altında birleştirir (ProductAlias). Başarıda mesaj döner."""
    canonical = (canonical or "").strip()[:180]
    if not canonical and selected:
        canonical = selected[0]
    names = {_norm_product(n): n for n in selected}
    canonical_key = _norm_product(canonical)
    names.pop(canonical_key, None)
    if not canonical or not names:
        return None
    existing = {a.alias_key: a for a in ProductAlias.query.filter_by(user_id=user_id).all()}
    # Ana ad başka bir gruba bağlıysa o grubu çöz; seçilen adların altındaki eşleşmeleri de yeni ana ada taşı.
    if canonical_key in existing:
        db.session.delete(existing.pop(canonical_key))
    for a in existing.values():
        if _norm_product(a.canonical_name) in names:
            a.canonical_name = canonical
    for key, name in names.items():
        row = existing.get(key) or ProductAlias(user_id=user_id, alias_key=key)
        row.alias_name, row.canonical_name = name, canonical
        db.session.add(row)
    # Ana ürünün maliyeti yoksa eşleşen adlardan birinin maliyetini kullan.
    costs = {_norm_product(c.product_name): c for c in ProductCost.query.filter_by(user_id=user_id).all()}
    copied = None
    if canonical_key not in costs:
        donor = next((costs[k] for k in names if k in costs), None)
        if donor:
            db.session.add(ProductCost(user_id=user_id, platform="all", product_key=canonical_key,
                                       product_name=canonical, unit_cost=donor.unit_cost))
            copied = donor
    db.session.commit()
    msg = f"{len(names)} ürün “{canonical}” altında birleştirildi."
    if copied:
        msg += f" Maliyet olarak “{copied.product_name}” için girdiğin {copied.unit_cost:.2f} TL kullanıldı."
    return msg


@dashboard_bp.route("/urun-eslestirme", methods=["GET", "POST"])
@login_required
def product_aliases():
    """Platformlarda farklı adla gelen aynı ürünü tek ürün olarak birleştirme."""
    if request.method == "POST":
        action = request.form.get("action")
        if action == "unlink":
            row = ProductAlias.query.filter_by(user_id=current_user.id, id=request.form.get("alias_id", type=int)).first()
            if row:
                name = row.alias_name
                db.session.delete(row)
                db.session.commit()
                flash(f"“{name}” artık ayrı ürün olarak sayılacak.", "success")
            return redirect(url_for("dashboard.product_aliases"))
        selected = [n.strip()[:180] for n in request.form.getlist("names") if n.strip()]
        msg = _merge_product_names(current_user.id, selected, request.form.get("canonical"))
        if not msg:
            flash("Birleştirmek için en az iki ürün seç ve ana adı belirle.", "warning")
            return redirect(url_for("dashboard.product_aliases"))
        flash(msg, "success")
        return redirect(url_for("dashboard.product_aliases"))

    since = datetime.utcnow() - timedelta(days=365)
    seen = {}
    for order in Order.query.filter(Order.user_id == current_user.id, Order.created_at >= since).all():
        if _is_cancelled_order(order) or _is_refunded_order(order):
            continue
        for item in _raw_cost_product_lines(order.platform, _parse_raw_json(order.raw_json)):
            key = _norm_product(item["name"])
            row = seen.setdefault(key, {"name": item["name"], "quantity": 0.0, "platforms": set()})
            row["quantity"] += item["quantity"]
            row["platforms"].add(order.platform)
    alias_rows = ProductAlias.query.filter_by(user_id=current_user.id).order_by(ProductAlias.canonical_name, ProductAlias.alias_name).all()
    alias_keys = {a.alias_key for a in alias_rows}
    groups = {}
    for a in alias_rows:
        groups.setdefault(a.canonical_name, []).append(a)
    products = sorted([dict(v, key=k, linked=k in alias_keys) for k, v in seen.items()],
                      key=lambda r: r["name"].casefold())
    free_names = [p["name"] for p in products if not p["linked"]]
    suggestions = alias_suggestions(free_names)
    return render_template("dashboard/product_aliases.html", products=products, groups=groups,
                           suggestions=suggestions, quantities={k: v["quantity"] for k, v in seen.items()})


_COST_TR = str.maketrans("çğıöşüâîû", "cgiosuaiu")
_COST_SIZE = {"buyuk", "kucuk", "orta", "l", "m", "s", "xl", "small", "medium", "large", "double", "tek", "cift"}
_COST_FILLER = {"ve", "ile", "adet", "porsiyon", "boy", "bardak", "menu", "menusu"}


def _cost_tokens(name: str) -> list:
    text = (name or "").replace("İ", "i").replace("I", "ı").casefold().translate(_COST_TR)
    text = re.sub(r"\d+\s*(ml|cl|lt|l|gr|g|oz)\b", " ", text)
    words = []
    for w in re.sub(r"[^a-z0-9 ]+", " ", text).split():
        if w in ("iced", "buzlu"):
            w = "ice"
        if w not in _COST_FILLER:
            words.append(w)
    return words


def cost_suggestions(missing: list, existing: list) -> dict:
    """Maliyeti olmayan ürünler için daha önce girilmiş benzer adlı ürünün maliyetini önerir.
    Dönüş: {eksik_ad: {"name": benzer ürün, "cost": maliyet, "exact": boy farkı yok mu}}"""
    from difflib import SequenceMatcher
    known = []
    for row in existing:
        if row.unit_cost is None or not row.product_name:
            continue
        tokens = _cost_tokens(row.product_name)
        if tokens:
            known.append((row, tokens, " ".join(t for t in tokens if t not in _COST_SIZE)))
    out = {}
    for name in missing:
        tokens = _cost_tokens(name)
        core = " ".join(t for t in tokens if t not in _COST_SIZE)
        if not core:
            continue
        best, best_score = None, 0.0
        for row, row_tokens, row_core in known:
            if not row_core:
                continue
            if row_core == core:
                score = 1.0 if row_tokens == tokens else 0.95
            else:
                score = SequenceMatcher(None, core, row_core).ratio()
                a, b = set(core.split()), set(row_core.split())
                if a and b and (a <= b or b <= a):
                    score = max(score, 0.82)
            if ("ice" in tokens) != ("ice" in row_tokens):
                score = min(score, 0.6)          # sıcak ↔ buzlu ürün birbirine önerilmesin
            if score > best_score:
                best, best_score = (row, row_tokens), score
        if best and best_score >= 0.82:
            row, row_tokens = best
            out[name] = {"name": row.product_name, "cost": round(float(row.unit_cost), 2),
                         "exact": row_tokens == tokens or (best_score >= 0.95 and set(row_tokens) == set(tokens))}
    return out


def _cost_product_category(name: str) -> str:
    text = (name or "").casefold()
    if any(word in text for word in ("ayran", "kahve", "latte", "americano", "çay", "cay", "mocha", "soda", "su ", "ice", "matcha", "cola", "şerbet", "serbet")):
        return "İçecekler"
    if any(word in text for word in ("kek", "pasta", "kurabiye", "cookie", "tiramisu", "tatlı", "tatli", "dondurma", "marlenka", "brownie")):
        return "Tatlılar"
    if any(word in text for word in ("poşet", "poset", "peçete", "pecete", "viyol", "paket", "çatal", "catal", "sos")):
        return "Paketleme / Ekstra"
    if any(word in text for word in ("sandviç", "sandvic", "tost", "burger", "köfte", "kofte", "döner", "doner", "pizza", "çorba", "corba", "ekmek", "salata", "makarna", "tavuk")):
        return "Yiyecekler"
    return "Diğer"


def _order_action_redirect(order: Order):
    if request.form.get("return_to") == "active_orders":
        return_path = request.form.get("return_path", "")
        active_path = url_for("dashboard.active_orders")
        if return_path.startswith(active_path):
            return redirect(return_path)
        return redirect(active_path)
    return redirect(url_for("dashboard.order_detail", order_id=order.id))


@dashboard_bp.route("/siparis/<int:order_id>/getir-durum", methods=["POST"])
@login_required
def update_getir_order_status(order_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user.id, platform="getir").first_or_404()
    action = request.form.get("action", "").strip()
    detail = _order_detail_context(order)
    actions = {item["action"]: item for item in _getir_order_actions(order, detail)}
    selected = actions.get(action)
    if not selected:
        flash("Bu sipariş durumu için Getir işlemi kullanılamaz.", "warning")
        return _order_action_redirect(order)
    if selected.get("disabled"):
        flash(selected.get("disabled_reason") or "Bu işlem için biraz beklemek gerekiyor.", "warning")
        return _order_action_redirect(order)

    intg = Integration.query.filter_by(user_id=current_user.id, platform="getir", is_active=True).first()
    if not intg or not intg.getir_restaurant_secret_key:
        flash("Getir bağlantısı eksik. Önce Restaurant Secret Key kaydedilmeli.", "danger")
        return _order_action_redirect(order)
    if not current_app.config.get("GETIR_APP_SECRET_KEY"):
        flash("GETIR_APP_SECRET_KEY Railway tarafında tanımlı değil.", "danger")
        return _order_action_redirect(order)

    try:
        getir.update_order_status(
            order.external_id,
            action,
            current_app.config.get("GETIR_APP_SECRET_KEY"),
            intg.getir_restaurant_secret_key,
            current_app.config.get("GETIR_API_BASE"),
        )
        order.status = selected["next_status"]
        db.session.commit()
        flash(f"Getir siparişi güncellendi: {selected['label']}", "success")
    except Exception as e:
        intg.last_error = str(e)[:300]
        db.session.commit()
        flash(f"Getir işlemi başarısız: {e}", "danger")
    return _order_action_redirect(order)


@dashboard_bp.route("/siparis/<int:order_id>/trendyolgo-aksiyon", methods=["POST"])
@login_required
def update_trendyolgo_order(order_id):
    order = (
        Order.query.filter_by(id=order_id, user_id=current_user.id)
        .filter(Order.platform.in_([TGO_FOOD_PLATFORM, TGO_MARKET_PLATFORM]))
        .first_or_404()
    )
    action = request.form.get("action", "").strip()
    detail = _order_detail_context(order)
    selected = {item["action"]: item for item in _tgo_order_actions(order, detail)}.get(action)
    if not selected:
        flash("Bu Trendyol Go siparişi için işlem kullanılamaz.", "warning")
        return _order_action_redirect(order)

    intg = Integration.query.filter_by(user_id=current_user.id, platform=order.platform, is_active=True).first()
    if not intg or not intg.tgo_supplier_id or not intg.tgo_api_key or not intg.tgo_api_secret:
        flash("Trendyol Go API bilgileri eksik.", "danger")
        return _order_action_redirect(order)

    try:
        tgo.update_package_status(
            intg.tgo_supplier_id,
            intg.tgo_api_key,
            intg.tgo_api_secret,
            order.external_id,
            selected["api_action"],
            total_price=order.total_price,
            service=_tgo_service_for_platform(order.platform),
        )
        raw = detail.get("raw") or {}
        order.status = selected["next_status"]
        raw["packageStatus"] = selected["next_status"]
        raw["status"] = selected["next_status"]
        order.raw_json = json.dumps(raw, ensure_ascii=False)
        intg.last_sync_at = datetime.utcnow()
        intg.last_error = None
        db.session.commit()
        flash(f"Trendyol Go işlemi gönderildi: {selected['label']}", "success")
    except Exception as e:
        intg.last_error = f"Trendyol Go sipariş işlemi: {e}"[:300]
        db.session.commit()
        flash(f"Trendyol Go işlemi gönderilemedi: {e}", "danger")
    return _order_action_redirect(order)


@dashboard_bp.route("/siparis/<int:order_id>/migros-aksiyon", methods=["POST"])
@login_required
def update_migros_order(order_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user.id, platform="migros").first_or_404()
    action = request.form.get("action", "").strip()
    detail = _order_detail_context(order)
    actions = {item["action"]: item for item in _migros_order_actions(order, detail)}
    selected = actions.get(action)
    if not selected:
        flash("Bu Migros siparişi için işlem kullanılamaz.", "warning")
        return _order_action_redirect(order)

    intg = Integration.query.filter_by(user_id=current_user.id, platform="migros", is_active=True).first()
    if not intg or not intg.migros_api_key or not intg.migros_store_id:
        flash("Migros API Key ve Store ID bilgileri eksik.", "danger")
        return _order_action_redirect(order)
    secret = current_app.config.get("MIGROS_SECRET_KEY", "")
    if not secret:
        flash("MIGROS_SECRET_KEY Railway tarafında tanımlı değil.", "danger")
        return _order_action_redirect(order)

    raw = detail.get("raw") or {}
    base_url = current_app.config.get("MIGROS_API_BASE")
    cancel_reason_id = request.form.get("cancel_reason_id", "").strip()
    if action in {"reject", "cancel"} and not cancel_reason_id:
        flash("Migros red/iptal işlemi için iptal sebebi seçilmelidir.", "warning")
        return _order_action_redirect(order)

    try:
        if action == "cancel":
            user_id = _migros_user_id(raw)
            if not user_id:
                flash("Migros iptal işlemi için sipariş payload'unda User ID bulunamadı.", "danger")
                return _order_action_redirect(order)
            migros.cancel_order(
                order.external_id,
                intg.migros_store_id,
                user_id,
                cancel_reason_id,
                intg.migros_api_key,
                secret,
                base_url,
            )
            next_status = "Cancelled"
        else:
            next_status = selected["next_status"]
            migros.update_order_status(
                order.external_id,
                next_status,
                intg.migros_store_id,
                intg.migros_api_key,
                secret,
                cancel_reason_id=cancel_reason_id if action == "reject" else None,
                base_url=base_url,
            )
        order.status = next_status
        raw["status"] = next_status
        order.raw_json = json.dumps(raw, ensure_ascii=False)
        order.mark_status_notified(next_status)
        intg.last_sync_at = datetime.utcnow()
        intg.last_error = None
        db.session.commit()

        user = current_user
        amount = f"{order.total_price or 0:.2f} ₺"
        items = migros.summarize_items(raw)
        status_message = migros.format_order_status_update(
            raw,
            next_status,
            cancel_reason_id=cancel_reason_id,
        )
        is_problem = next_status in {migros.ORDER_STATUS_REJECTED, "Cancelled"}
        should_notify = intg.notify_cancel if is_problem else intg.notify_status_change
        if should_notify:
            title = (
                "Sipariş reddedildi · Migros Yemek"
                if next_status == migros.ORDER_STATUS_REJECTED
                else "Sipariş iptal · Migros Yemek"
                if next_status == "Cancelled"
                else f"{status_label(next_status)} · Migros Yemek"
            )
            send_to_user(
                user,
                status_message,
                wa=[title, order.order_number or order.external_id, items, amount],
            )
            print(
                f"[MIGROS] manuel durum bildirimi "
                f"#{order.order_number or order.external_id} -> {next_status} "
                f"(user={order.user_id})"
            )
        flash(f"Migros işlemi gönderildi: {selected['label']}", "success")
    except Exception as e:
        intg.last_error = f"Migros sipariş işlemi: {e}"[:300]
        db.session.commit()
        flash(f"Migros işlemi gönderilemedi: {e}", "danger")
    return _order_action_redirect(order)


@dashboard_bp.route("/siparis/<int:order_id>/yemeksepeti-aksiyon", methods=["POST"])
@login_required
def update_yemeksepeti_order(order_id):
    order = Order.query.filter_by(
        id=order_id, user_id=current_user.id, platform=ys.PLATFORM
    ).first_or_404()
    action = request.form.get("action", "").strip()
    selected = {item["action"]: item for item in _yemeksepeti_order_actions(order)}.get(action)
    if not selected:
        flash("Bu Yemeksepeti siparişi için işlem kullanılamaz.", "warning")
        return _order_action_redirect(order)
    if selected.get("disabled"):
        flash(selected.get("disabled_reason") or "Bu işlem şu anda kullanılamıyor.", "warning")
        return _order_action_redirect(order)
    pe_raw = _parse_raw_json(order.raw_json)
    if pe.is_posentegra(pe_raw):
        return _run_posentegra_action(order, pe_raw, selected)

    intg = Integration.query.filter_by(
        user_id=current_user.id, platform=ys.PLATFORM, is_active=True
    ).first()
    if not intg or not (intg.ys_vendor_id or intg.ys_store_id):
        flash("Yemeksepeti POS remoteId bilgisi eksik.", "danger")
        return _order_action_redirect(order)
    username = current_app.config.get("YEMEKSEPETI_POS_USERNAME", "")
    password = current_app.config.get("YEMEKSEPETI_POS_PASSWORD", "")
    if not username or not password:
        flash("Yemeksepeti POS credential bilgileri henüz tanımlanmadı.", "danger")
        return _order_action_redirect(order)

    raw = _parse_raw_json(order.raw_json)
    reason = request.form.get("rejection_reason", "TOO_BUSY").strip().upper()
    method, callback_url, body, next_status = ys.pos_action(
        raw, action, str(order.id), rejection_reason=reason
    )

    try:
        ys.send_pos_callback(
            method,
            callback_url,
            body,
            username,
            password,
            intg.ys_environment or "live",
            current_app.config.get("YEMEKSEPETI_POS_API_BASE", ""),
        )
        order.status = next_status
        order.raw_json = json.dumps(raw, ensure_ascii=False)
        intg.last_sync_at = datetime.utcnow()
        intg.last_error = None
        db.session.commit()
        flash(f"Yemeksepeti işlemi gönderildi: {selected['label']}", "success")
    except ys.PosConflict as e:
        if action == "accept" and e.retryable:
            _retry_ys_accept_async(current_app._get_current_object(), order.id, method, callback_url, body,
                                   next_status, intg.ys_environment or "live")
            flash("Yemeksepeti siparişi henüz kabule hazır değil; SiparişGeldi 5 dakika boyunca 10 saniyede bir "
                  "tekrar deneyecek. Sayfayı birazdan yenile.", "info")
        else:
            intg.last_error = f"Yemeksepeti sipariş işlemi: {e}"[:300]
            db.session.commit()
            flash(f"Yemeksepeti işlemi yapılamadı ({e.current_state or 'durum uygun değil'}). "
                  "Sipariş iptal edilmiş olabilir.", "warning")
    except Exception as e:
        intg.last_error = f"Yemeksepeti sipariş işlemi: {e}"[:300]
        db.session.commit()
        current_app.logger.warning("Yemeksepeti POS islemi basarisiz order_id=%s: %s", order.id, e)
        flash(f"Yemeksepeti işlemi gönderilemedi: {e}", "danger")
    return _order_action_redirect(order)


@dashboard_bp.route("/aktif-siparisler")
@login_required
def active_orders():
    page = request.args.get("page", 1, type=int)
    platform = request.args.get("platform", "").strip()
    status_group = request.args.get("durum", "aktif").strip() or "aktif"
    search = request.args.get("q", "").strip()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()

    base_query = Order.query.filter_by(user_id=current_user.id)
    base_query = _apply_active_common_filters(base_query, platform, search, date_from, date_to)
    query = base_query

    now = datetime.utcnow()
    query = _apply_status_group_filter(query, status_group, now)

    filtered_total = query.with_entities(func.coalesce(func.sum(Order.total_price), 0)).scalar() or 0
    orders_paged = query.order_by(Order.created_at.desc()).paginate(page=page, per_page=30, error_out=False)
    rows = [_active_order_row(order, now, include_quick_action=True) for order in orders_paged.items]

    all_user_orders = base_query.with_entities(Order.status, Order.created_at).all()
    counts = _active_order_counts(all_user_orders, now)
    latest_order_id = db.session.query(func.max(Order.id)).filter_by(user_id=current_user.id).scalar() or 0
    table_orders = _open_table_orders(current_user.id) if status_group == "aktif" else []

    return render_template(
        "dashboard/active_orders.html",
        table_orders=table_orders,
        orders=orders_paged,
        rows=rows,
        counts=counts,
        filtered_total=filtered_total,
        latest_order_id=latest_order_id,
        filters={
            "platform": platform,
            "durum": status_group,
            "q": search,
            "date_from": date_from,
            "date_to": date_to,
        },
        groups=_status_group_options(),
    )


@dashboard_bp.route("/siparis/<int:order_id>/sil", methods=["POST"])
@login_required
def delete_order(order_id):
    """Test/hatalı siparişi kalıcı siler (yalnız SiparişGeldi kaydı)."""
    order = Order.query.filter_by(id=order_id, user_id=current_user.id).first_or_404()
    if request.form.get("confirm") != "1":
        flash("Silmek için onay kutusunu işaretleyin.", "error")
        return redirect(url_for("dashboard.order_detail", order_id=order.id))
    label = f"#{order.order_number or order.id}"
    db.session.delete(order)
    db.session.commit()
    flash(f"{label} numaralı sipariş silindi.", "success")
    return redirect(url_for("dashboard.orders"))


def _open_table_orders(user_id):
    """Bugünün bekleyen / hazırlanan masa (QR menü) siparişleri — notları kaybolmasın diye aktif ekranda."""
    from models import TableOrder
    from routes.menu import _today_start_utc
    return (TableOrder.query
            .filter(TableOrder.user_id == user_id, TableOrder.created_at >= _today_start_utc(),
                    TableOrder.status.in_(("new", "preparing")))
            .order_by(TableOrder.id.asc()).limit(30).all())


@dashboard_bp.route("/aktif-siparisler/temizle", methods=["POST"])
@login_required
def clear_active_orders():
    """Aktif listedeki eski kayıtları gizler; sipariş geçmişinden silmez."""
    orders = (
        Order.query
        .filter(Order.user_id == current_user.id)
        .filter(or_(Order.status.is_(None), ~Order.status.in_(sorted(ACTIVE_EXCLUDED_STATUSES))))
        .filter(Order.active_hidden_at.is_(None))
        .all()
    )
    cleared_count = len(orders)
    if orders:
        cleared_at = datetime.utcnow()
        for order in orders:
            order.active_hidden_at = cleared_at
        db.session.commit()
    flash(f"{cleared_count} aktif sipariş listeden kaldırıldı. Sipariş geçmişinde duruyor.", "success")
    return redirect(url_for("dashboard.active_orders"))


@dashboard_bp.route("/aktif-siparisler/yeni-kontrol")
@login_required
def active_orders_check():
    """Aktif ekran açik kalirken kullanicinin yeni siparislerini döndürür."""
    since_id = request.args.get("since_id", -1, type=int)
    if since_id is None:
        since_id = -1
    watch_id = request.args.get("watch_id", 0, type=int) or 0
    watch_ids = {int(value) for value in request.args.get("watch_ids", "").split(",") if value.isdigit()}
    if watch_id:
        watch_ids.add(watch_id)
    latest_order_id = db.session.query(func.max(Order.id)).filter_by(user_id=current_user.id).scalar() or 0
    watch_pending = None
    pending_by_id = {}
    if watch_ids:
        watched_orders = Order.query.filter(Order.user_id == current_user.id, Order.id.in_(watch_ids)).all()
        for watched_order in watched_orders:
            pending_by_id[str(watched_order.id)] = bool(
                watched_order.status in POPUP_STATUSES or not (watched_order.status or "").strip()
            )
        watch_pending = pending_by_id.get(str(watch_id), False) if watch_id else None
    # since_id bilinmiyorsa (-1: sayfa son siparişi bilmeden açıldı) geçmiş siparişleri yeniden gösterme.
    if since_id < 0 or latest_order_id <= since_id:
        return jsonify({"latest_id": latest_order_id, "orders": [], "watch_pending": watch_pending, "pending_by_id": pending_by_id})

    # Yalnızca henüz kabul edilmemiş siparişler için uyarı çıkar; platform arayüzünden kabul edilmiş,
    # hazırlanan ya da yola çıkmış siparişler sessizce geçer.
    new_orders = (
        Order.query
        .filter(Order.user_id == current_user.id, Order.id > since_id)
        .filter(Order.active_hidden_at.is_(None))
        .filter(or_(Order.status.is_(None), Order.status == "", Order.status.in_(sorted(POPUP_STATUSES))))
        .order_by(Order.id.asc())
        .limit(20)
        .all()
    )
    if not new_orders:
        return jsonify({"latest_id": latest_order_id, "orders": [], "watch_pending": watch_pending, "pending_by_id": pending_by_id})
    payload = []
    for order in new_orders:
        raw = _parse_raw_json(order.raw_json)
        payload.append({
            "id": order.id,
            "order_number": order.order_number or order.external_id or str(order.id),
            "platform": platform_label(order.platform),
            "status": status_label(order.status),
            "items": _active_order_items_summary(order, raw),
            "total": f"{float(order.total_price or 0):.2f} TL",
            "created_at": to_local(order.created_at).strftime("%d.%m.%Y %H:%M") if order.created_at else "",
            "url": url_for("dashboard.order_detail", order_id=order.id),
        })
    next_since_id = new_orders[-1].id if len(new_orders) >= 20 else latest_order_id
    return jsonify({"latest_id": next_since_id, "orders": payload, "watch_pending": watch_pending, "pending_by_id": pending_by_id})


def _apply_active_common_filters(query, platform: str, search: str, date_from: str, date_to: str):
    query = query.filter(Order.active_hidden_at.is_(None))
    if platform:
        query = query.filter_by(platform=platform)
    if search:
        like = f"%{search}%"
        query = query.filter(or_(
            Order.order_number.ilike(like),
            Order.external_id.ilike(like),
            Order.customer_note.ilike(like),
        ))

    start_dt = _parse_date_start(date_from)
    end_dt = _parse_date_end(date_to)
    if date_from and not start_dt:
        flash("Başlangıç tarihi okunamadı.", "warning")
    if date_to and not end_dt:
        flash("Bitiş tarihi okunamadı.", "warning")
    if start_dt:
        query = query.filter(Order.created_at >= start_dt)
    if end_dt:
        query = query.filter(Order.created_at < end_dt)
    return query


def _apply_status_group_filter(query, group: str, now: datetime):
    if group == "geciken":
        warning_before = now - timedelta(seconds=UNACCEPTED_WARNING_SECONDS)
        return query.filter(Order.status.in_(sorted(PENDING_STATUSES)), Order.created_at <= warning_before)

    status_filter = _status_filter(group)
    if status_filter["include"]:
        query = query.filter(Order.status.in_(sorted(status_filter["include"])))
    if status_filter["exclude"]:
        query = query.filter(or_(Order.status.is_(None), ~Order.status.in_(sorted(status_filter["exclude"]))))
    return query


def _utc_day_bounds(start_day, end_day):
    """Türkiye takvimindeki [start_day..end_day] aralığının UTC (saat dilimsiz) sınırları."""
    start = TURKEY_TZ.localize(datetime.combine(start_day, datetime.min.time()))
    end = TURKEY_TZ.localize(datetime.combine(end_day + timedelta(days=1), datetime.min.time()))
    return start.astimezone(pytz.utc).replace(tzinfo=None), end.astimezone(pytz.utc).replace(tzinfo=None)


def _valid_day(value: str):
    """YYYY-AA-GG; anlamsız yıllar (0001, 9999 …) tarih hesabını taşırdığı için geçersiz sayılır."""
    try:
        day = datetime.strptime((value or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None
    return day if 2015 <= day.year <= 2100 else None


def _parse_date_start(value: str):
    day = _valid_day(value)
    return _utc_day_bounds(day, day)[0] if day else None


def _parse_date_end(value: str):
    day = _valid_day(value)
    return _utc_day_bounds(day, day)[1] if day else None


def _status_filter(group: str) -> dict:
    if group == "bekleyen":
        return {"include": PENDING_STATUSES, "exclude": set()}
    if group == "hazirlaniyor":
        return {"include": PREPARING_STATUSES, "exclude": set()}
    if group == "yolda":
        return {"include": DELIVERY_STATUSES, "exclude": set()}
    if group == "sorunlu":
        return {"include": PROBLEM_STATUSES, "exclude": set()}
    if group == "iptal":
        return {"include": CANCELLED_STATUSES, "exclude": set()}
    if group == "iade":
        return {"include": REFUNDED_STATUSES, "exclude": set()}
    if group == "tamamlanan":
        return {"include": DONE_STATUSES, "exclude": set()}
    if group == "tumu":
        return {"include": set(), "exclude": set()}
    return {"include": set(), "exclude": ACTIVE_EXCLUDED_STATUSES}


def _status_group_options() -> list:
    return [
        ("aktif", "Aktif"),
        ("bekleyen", "Kabul bekleyen"),
        ("geciken", "Kabul geciken"),
        ("hazirlaniyor", "Hazırlanıyor"),
        ("yolda", "Yolda"),
        ("sorunlu", "Sorunlu"),
        ("iptal", "İptal"),
        ("iade", "İade"),
        ("tamamlanan", "Tamamlanan"),
        ("tumu", "Tümü"),
    ]


def _active_order_row(order: Order, now: datetime, include_quick_action: bool = False) -> dict:
    age_seconds = int((now - order.created_at).total_seconds()) if order.created_at else 0
    is_pending = order.status in PENDING_STATUSES
    row = {
        "order": order,
        "age_minutes": max(0, age_seconds // 60),
        "is_unaccepted_warning": is_pending and age_seconds >= UNACCEPTED_WARNING_SECONDS,
        "group": _order_group(order.status),
    }
    if include_quick_action:
        raw = _parse_raw_json(order.raw_json)
        row["items_summary"] = _active_order_items_summary(order, raw)
        row["lines"] = _ticket_lines(order)
        row["quick_action"] = _quick_accept_action(order, raw)
    return row


def _ticket_lines(order: Order) -> list:
    """Fiş kartında ürünler alt alta: adet, ad ve seçenekler (mutfakta bir bakışta okunsun)."""
    try:
        items = _order_detail_context(order).get("items") or []
    except Exception:  # noqa: BLE001 — bozuk içerik ekranı düşürmesin; özet metin gösterilir
        return []
    lines = []
    for item in items:
        extras = [str(x) for x in item.get("details") or [] if x]
        extras += [str(o.get("label")) for o in item.get("options") or [] if isinstance(o, dict) and o.get("label")]
        if item.get("note"):
            extras.append(f"Not: {item['note']}")
        lines.append({"qty": item.get("quantity") or 1, "name": item.get("name") or "Ürün", "extras": extras})
    return lines


def _active_order_items_summary(order: Order, raw: dict) -> str:
    try:
        if order.platform == "migros":
            return migros.summarize_items_for_display(raw, max_items=3)
        if order.platform == "getir":
            return getir.summarize_items(raw, max_items=3)
        if order.platform in {TGO_FOOD_PLATFORM, TGO_MARKET_PLATFORM}:
            return tgo.summarize_items(raw, max_items=3)
        if order.platform == tmp.PLATFORM:
            return tmp.summarize_items(raw, max_items=3)
        if order.platform == hb.PLATFORM:
            return hb.summarize_items(raw, max_items=3)
        if order.platform == ys.PLATFORM:
            return ys.summarize_items(raw, max_items=3)
        if order.platform == "adisyo":
            names = [f"{p.get('name')} x{p.get('quantity')}" for p in raw.get("products") or []
                     if isinstance(p, dict) and not p.get("child")]
            return ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "") if names else "-"
    except Exception:
        pass
    return "-"


def _quick_accept_action(order: Order, raw: dict) -> dict:
    if order.status in ACTIVE_EXCLUDED_STATUSES:
        return None

    if order.platform == "migros" and order.status in {"NEW_PENDING", "Created", "Pending", "New", ""}:
        return {
            "endpoint": "dashboard.update_migros_order",
            "action": "approve",
            "label": "Kabul et",
        }

    if order.platform == "getir":
        action = "verify_scheduled" if order.status == "Scheduled" else "verify"
        if order.status in {"Scheduled", "Created", "NEW_PENDING", "Pending", "New"}:
            return {
                "endpoint": "dashboard.update_getir_order_status",
                "action": action,
                "label": "Kabul et",
            }

    if order.platform in {TGO_FOOD_PLATFORM, TGO_MARKET_PLATFORM}:
        package_status = raw.get("packageStatus") or raw.get("status") or order.status
        if package_status in {"Created", "NEW_PENDING", "Pending", "New", ""}:
            return {
                "endpoint": "dashboard.update_trendyolgo_order",
                "action": "pick",
                "label": "Kabul et",
            }

    if order.platform == ys.PLATFORM and order.status == ys.STATUS_RECEIVED:
        return {
            "endpoint": "dashboard.update_yemeksepeti_order",
            "action": "accept",
            "label": "Kabul et",
        }

    return None


def _active_order_counts(orders: list, now: datetime) -> dict:
    counts = {
        "active": 0,
        "pending": 0,
        "preparing": 0,
        "delivery": 0,
        "problem": 0,
        "cancelled": 0,
        "refunded": 0,
        "done": 0,
        "warning": 0,
    }
    for order in orders:
        group = _order_group(order.status)
        if group in counts:
            counts[group] += 1
        if order.status in CANCELLED_STATUSES:
            counts["cancelled"] += 1
        if order.status in REFUNDED_STATUSES:
            counts["refunded"] += 1
        if order.status not in ACTIVE_EXCLUDED_STATUSES:
            counts["active"] += 1
        if _active_order_row(order, now)["is_unaccepted_warning"]:
            counts["warning"] += 1
    return counts


def _getir_order_actions(order: Order, detail: dict = None) -> list:
    if order.platform != "getir" or order.status in ACTIVE_EXCLUDED_STATUSES:
        return []
    detail = detail or _order_detail_context(order)
    raw = detail.get("raw") or {}
    delivery_type = getir._as_int(getir._first(raw, "deliveryType", "deliveryProvider"))
    status = order.status or ""
    actions = []

    if status == "Scheduled":
        actions.append({"action": "verify_scheduled", "label": "İleri tarihli onayla", "next_status": "ScheduledApproved"})
    elif status in {"Created", "NEW_PENDING", "Pending", "New"}:
        actions.append({"action": "verify", "label": "Onayla", "next_status": "Approved"})
    elif status in {"Approved", "ScheduledApproved"}:
        actions.append({"action": "prepare", "label": "Hazırlanıyor yap", "next_status": "Picking"})
    elif status in {"Picking", "Prepared"}:
        if delivery_type == 1:
            actions.append({"action": "handover", "label": "Getir kuryesine teslim", "next_status": "Shipped"})
        else:
            actions.append({"action": "deliver", "label": "Teslim edildi yap", "next_status": "Delivered"})

    if actions and order.updated_at:
        elapsed = (datetime.utcnow() - order.updated_at).total_seconds()
        if status not in {"Created", "NEW_PENDING", "Pending", "New", "Scheduled"} and elapsed < 60:
            remaining = max(1, int(60 - elapsed))
            for item in actions:
                item["disabled"] = True
                item["disabled_reason"] = f"Getir kuralı gereği sonraki işlem için {remaining} sn bekle."
    return actions


def _tgo_order_actions(order: Order, detail: dict = None) -> list:
    if order.platform not in {TGO_FOOD_PLATFORM, TGO_MARKET_PLATFORM} or str(order.external_id or "").startswith("claim:"):
        return []
    status = order.status or ""
    raw = (detail or {}).get("raw") or _parse_raw_json(order.raw_json)
    package_status = raw.get("packageStatus") or raw.get("status") or status
    actions = []
    if package_status in {"Created", "NEW_PENDING", "Pending", "New", ""}:
        actions.append({
            "action": "pick",
            "api_action": "pick",
            "label": "Siparişi onayla",
            "next_status": "Picking",
        })
    elif package_status == "Picking":
        actions.append({
            "action": "invoice",
            "api_action": "invoice",
            "label": "Hazırlandı yap",
            "next_status": "Invoiced",
        })
    elif package_status == "Invoiced" and order.platform == TGO_FOOD_PLATFORM:
        actions.append({
            "action": "ship",
            "api_action": "ship",
            "label": "Yola çıktı yap",
            "next_status": "Shipped",
        })
    elif package_status == "Shipped" and order.platform == TGO_FOOD_PLATFORM:
        actions.append({
            "action": "deliver",
            "api_action": "deliver",
            "label": "Teslim edildi yap",
            "next_status": "Delivered",
        })
    return actions


def _yemeksepeti_order_actions(order: Order, detail: dict = None) -> list:
    if order.platform != ys.PLATFORM or order.status in ACTIVE_EXCLUDED_STATUSES:
        return []
    detail = detail or _order_detail_context(order)
    raw = detail.get("raw") or {}
    if pe.is_posentegra(raw):
        return _posentegra_order_actions(order, raw)
    status = order.status or ys.STATUS_RECEIVED
    actions = []

    urls = ys.callback_urls(raw)
    if status == ys.STATUS_RECEIVED:
        if urls.get("orderAcceptedUrl"):
            actions.append({"action": "accept", "label": "Kabul et", "next_status": ys.STATUS_ACCEPTED})
        if urls.get("orderRejectedUrl"):
            actions.append({"action": "reject", "label": "Reddet", "next_status": ys.STATUS_REJECTED, "needs_reason": True})
    if status in {ys.STATUS_RECEIVED, ys.STATUS_ACCEPTED} and urls.get("orderPreparedUrl"):
        actions.append({"action": "prepared", "label": "Hazırlandı yap", "next_status": ys.STATUS_PREPARED})
    if status in {ys.STATUS_ACCEPTED, ys.STATUS_PREPARED} and urls.get("orderPickedUpUrl"):
        actions.append({"action": "picked_up", "label": "Teslim alındı yap", "next_status": ys.STATUS_DISPATCHED})

    intg = Integration.query.filter_by(
        user_id=order.user_id, platform=ys.PLATFORM, is_active=True
    ).first()
    disabled_reason = None
    if not intg or not (intg.ys_vendor_id or intg.ys_store_id):
        disabled_reason = "Önce Yemeksepeti POS remoteId bilgisini kaydet."
    elif not current_app.config.get("YEMEKSEPETI_POS_USERNAME") or not current_app.config.get("YEMEKSEPETI_POS_PASSWORD"):
        disabled_reason = "Yemeksepeti POS credential bilgileri geldiğinde bu işlem açılacak."
    if disabled_reason:
        for item in actions:
            item["disabled"] = True
            item["disabled_reason"] = disabled_reason
    return actions


def _retry_ys_accept_async(app, order_id, method, callback_url, body, next_status, environment):
    """Delivery Hero: 409 + ASSIGNED_TO_TRANSPORT/WAITING_FOR_ACKNOWLEDGEMENT → ~10 sn arayla 5 dk tekrar dene."""
    import threading
    import time as _time

    def worker():
        with app.app_context():
            deadline = _time.time() + 300
            while _time.time() < deadline:
                _time.sleep(10)
                try:
                    ys.send_pos_callback(method, callback_url, body, app.config.get("YEMEKSEPETI_POS_USERNAME", ""),
                                         app.config.get("YEMEKSEPETI_POS_PASSWORD", ""), environment,
                                         app.config.get("YEMEKSEPETI_POS_API_BASE", ""))
                except ys.PosConflict as exc:
                    if exc.retryable:
                        continue
                    app.logger.warning("Yemeksepeti kabul tekrar denemesi durdu order=%s: %s", order_id, exc)
                    return
                except Exception as exc:  # noqa: BLE001
                    app.logger.warning("Yemeksepeti kabul tekrar denemesi hata order=%s: %s", order_id, exc)
                    continue
                order = db.session.get(Order, order_id)
                if order:
                    order.status = next_status
                    db.session.commit()
                return
            app.logger.warning("Yemeksepeti kabul 5 dk içinde yapılamadı order=%s", order_id)

    if not app.config.get("TESTING"):
        threading.Thread(target=worker, daemon=True, name="ys-accept-retry").start()


def _posentegra_key_for(user_id: int) -> str:
    intg = Integration.query.filter_by(user_id=user_id, platform=ys.PLATFORM, is_active=True).first()
    return ((intg.pe_api_key if intg else "") or current_app.config.get("POSENTEGRA_API_KEY", "")), intg


def _posentegra_reasons(order: Order, raw: dict, api_key: str) -> list:
    """İptal nedenleri (siparişe özel). Bir kez çekilir, siparişte saklanır."""
    cached = (raw.get("_pe") or {}).get("reasons")
    if isinstance(cached, list):
        return cached
    try:
        reasons = pe.cancel_reasons(api_key, (raw.get("_pe") or {}).get("providerOrderId") or order.external_id,
                                    current_app.config.get("POSENTEGRA_API_BASE", ""))
    except pe.PosEntegraError as exc:
        current_app.logger.info("PosEntegra iptal nedenleri alınamadı order=%s: %s", order.id, exc)
        return []
    raw.setdefault("_pe", {})["reasons"] = reasons
    order.raw_json = json.dumps(raw, ensure_ascii=False)
    db.session.commit()
    return reasons


def _posentegra_order_actions(order: Order, raw: dict) -> list:
    status = order.status or ys.STATUS_RECEIVED
    actions = []
    if status == ys.STATUS_RECEIVED:
        actions.append({"action": "accept", "label": "Kabul et", "next_status": ys.STATUS_ACCEPTED})
        actions.append({"action": "reject", "label": "Reddet", "next_status": ys.STATUS_REJECTED, "needs_reason": True})
    elif status in pe.NEXT_STEP:
        next_status, label = pe.NEXT_STEP[status]
        actions.append({"action": "advance", "label": f"{label} yap", "next_status": next_status})
        if status in {ys.STATUS_ACCEPTED, ys.STATUS_PREPARED}:
            actions.append({"action": "cancel", "label": "İptal et", "next_status": ys.STATUS_CANCELLED, "needs_reason": True})
    api_key, _intg = _posentegra_key_for(order.user_id)
    if not api_key:
        for item in actions:
            item["disabled"] = True
            item["disabled_reason"] = "PosEntegra API anahtarı tanımlanınca bu işlem açılacak."
    for item in actions:
        if item.get("needs_reason"):
            item["reasons"] = []
    if api_key and any(a.get("needs_reason") for a in actions):
        reasons = _posentegra_reasons(order, raw, api_key)
        for item in actions:
            if item.get("needs_reason"):
                item["reasons"] = reasons
    return actions


def _run_posentegra_action(order: Order, raw: dict, selected: dict):
    api_key, intg = _posentegra_key_for(order.user_id)
    base = current_app.config.get("POSENTEGRA_API_BASE", "")
    info0 = raw.get("_pe") or {}
    internal = info0.get("internalId") or pe.internal_id({"id": info0.get("id")}) \
        or pe.internal_id({"id": info0.get("webhookId")})
    provider = info0.get("providerOrderId") or order.external_id
    ids = [i for i in dict.fromkeys([internal, provider]) if i]
    action = selected["action"]
    result, closed_on_platform, error = None, False, None
    for pid in ids:
        try:
            if action == "accept":
                result = pe.verify_order(api_key, pid, base)
            elif action == "advance":
                result = pe.change_status(api_key, pid, base)
            else:
                result = pe.cancel_order(api_key, pid, request.form.get("rejection_reason", "").strip(),
                                         request.form.get("note", "").strip()[:200], base)
            error = None
            break
        except pe.PosEntegraError as exc:
            error = exc
            if "404" not in str(exc):
                break
    if error is not None and "404" in str(error) and action == "advance":
        # PosEntegra siparişi artık takip etmiyor (platform kuryesi teslim almış / sipariş kapanmış):
        # paneli gerçek duruma getir, kullanıcıyı uyar.
        closed_on_platform, error = True, None
    if error is not None:
        if intg:
            intg.last_error = f"PosEntegra sipariş işlemi: {error}"[:300]
            db.session.commit()
        current_app.logger.warning("PosEntegra islemi basarisiz order_id=%s ids=%s: %s", order.id, ids, error)
        flash(f"Yemeksepeti işlemi gönderilemedi: {error}", "danger")
        return _order_action_redirect(order)
    order.status = selected["next_status"]
    info = raw.setdefault("_pe", {})
    if isinstance(result, dict):
        info["statusCode"] = result.get("newStatus", result.get("status", info.get("statusCode")))
    info.setdefault("history", []).append({"action": action, "at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                                           "result": result if isinstance(result, dict) else None})
    order.raw_json = json.dumps(raw, ensure_ascii=False)
    if intg:
        intg.last_sync_at, intg.last_error = datetime.utcnow(), None
    db.session.commit()
    if closed_on_platform:
        flash(f"PosEntegra bu siparişi artık takip etmiyor (kurye teslim almış olabilir); "
              f"panelde '{selected['label']}' olarak işaretlendi.", "warning")
    else:
        flash(f"Yemeksepeti işlemi gönderildi: {selected['label']}", "success")
    return _order_action_redirect(order)


def _migros_order_actions(order: Order, detail: dict = None) -> list:
    if order.platform != "migros" or order.status in ACTIVE_EXCLUDED_STATUSES:
        return []
    status = order.status or ""
    actions = []
    if status in {"NEW_PENDING", "Created", "Pending", "New", ""}:
        actions.append({"action": "approve", "label": "Onayla", "next_status": migros.ORDER_STATUS_APPROVED})
        actions.append({"action": "reject", "label": "Reddet", "next_status": migros.ORDER_STATUS_REJECTED, "needs_reason": True})
    elif status in {"Approved", "Prepared"}:
        if status == "Approved":
            actions.append({"action": "prepared", "label": "Hazırlandı yap", "next_status": migros.ORDER_STATUS_PREPARED})
        if status == "Prepared":
            actions.append({"action": "delivery", "label": "Yola çıktı yap", "next_status": migros.ORDER_STATUS_DELIVERY})
        actions.append({"action": "cancel", "label": "İptal et", "next_status": "Cancelled", "needs_reason": True})
    elif status == "Delivery":
        actions.append({"action": "completed", "label": "Tamamlandı yap", "next_status": migros.ORDER_STATUS_COMPLETED})
        actions.append({"action": "cancel", "label": "İptal et", "next_status": "Cancelled", "needs_reason": True})
    return actions


def _migros_cancel_reasons(intg: Integration = None) -> list:
    if not intg or not intg._migros_api_key:
        return []
    try:
        reasons = migros.get_cancel_reasons(intg.migros_api_key, current_app.config.get("MIGROS_API_BASE"))
    except Exception:
        return []
    cleaned = []
    for reason in reasons:
        reason_id = reason.get("reasonId") or reason.get("ReasonId") or reason.get("id")
        description = reason.get("description") or reason.get("Description") or reason.get("name") or reason.get("Name")
        if reason_id and description and "teknik" not in str(description).lower():
            cleaned.append({"reasonId": str(reason_id), "description": str(description)})
    return cleaned


def _order_group(status: str) -> str:
    if status in PENDING_STATUSES:
        return "pending"
    if status in PREPARING_STATUSES:
        return "preparing"
    if status in DELIVERY_STATUSES:
        return "delivery"
    if status in PROBLEM_STATUSES:
        return "problem"
    if status in DONE_STATUSES:
        return "done"
    return "active"


def _report_date_range(period: str, date_from: str, date_to: str):
    today = datetime.now(TURKEY_TZ).date()
    if period == "custom":
        parsed_from = _parse_date_value(date_from)
        parsed_to = _parse_date_value(date_to)
        start = parsed_from or today
        end = parsed_to or start
        if end < start:
            flash("Bitiş tarihi başlangıçtan önce olamaz; tarih aralığı düzeltilerek gösterildi.", "warning")
            start, end = end, start
        return start, end, f"{start.strftime('%d.%m.%Y')} - {end.strftime('%d.%m.%Y')}"

    if period == "weekly":
        start = today - timedelta(days=today.weekday())
        return start, today, f"{start.strftime('%d.%m.%Y')} - {today.strftime('%d.%m.%Y')}"
    if period == "monthly":
        start = today.replace(day=1)
        return start, today, start.strftime("%m.%Y")
    return today, today, today.strftime("%d.%m.%Y")


def _analytics_date_range(period: str, date_from: str, date_to: str):
    today = datetime.now(TURKEY_TZ).date()
    if period == "custom":
        start = _parse_date_value(date_from) or (today - timedelta(days=29))
        end = _parse_date_value(date_to) or today
        if end < start:
            start, end = end, start
        return start, end, f"{start.strftime('%d.%m.%Y')} - {end.strftime('%d.%m.%Y')}"

    days = {"7": 7, "30": 30, "90": 90, "365": 365}.get(period, 30)
    start = today - timedelta(days=days - 1)
    labels = {7: "Son 7 gün", 30: "Son 30 gün", 90: "Son 90 gün", 365: "Son 1 yıl"}
    return start, today, labels[days]


def _previous_calendar_week(end_date):
    current_week_start = end_date - timedelta(days=end_date.weekday())
    previous_start = current_week_start - timedelta(days=7)
    return previous_start, current_week_start - timedelta(days=1)


def _order_local_datetime(order: Order):
    value = order.created_at
    if not value:
        return None
    if value.tzinfo is None:
        value = pytz.utc.localize(value)
    return value.astimezone(TURKEY_TZ)


def _analytics_day_label(day) -> str:
    months = [
        "", "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
        "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık",
    ]
    days = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]
    return f"{day.day} {months[day.month]} {days[day.weekday()]}"


def _build_previous_week_summary(orders: list, week_start, week_end=None) -> dict:
    day_names = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]
    rows = []
    week_end = week_end or (week_start + timedelta(days=6))
    valid_orders = [
        order for order in orders
        if not _is_cancelled_order(order) and not _is_refunded_order(order)
    ]
    day_count = max(0, (week_end - week_start).days + 1)
    for offset in range(day_count):
        day = week_start + timedelta(days=offset)
        day_name = day_names[day.weekday()]
        day_orders = []
        platform_counts = {}
        for order in valid_orders:
            local_dt = _order_local_datetime(order)
            if not local_dt or local_dt.date() != day:
                continue
            day_orders.append(order)
            platform_counts[order.platform] = platform_counts.get(order.platform, 0) + 1
        platform_text = " · ".join(
            f"{platform_label(key)} {count}"
            for key, count in sorted(platform_counts.items(), key=lambda item: item[1], reverse=True)
        )
        rows.append({
            "date": day.strftime("%d.%m.%Y"),
            "day": day_name,
            "label": _analytics_day_label(day),
            "count": len(day_orders),
            "total": _sum_orders(day_orders),
            "platforms": platform_text or "—",
        })
    return {
        "start": week_start.strftime("%d.%m.%Y"),
        "end": (week_start + timedelta(days=6)).strftime("%d.%m.%Y"),
        "rows": rows,
        "count": len(valid_orders),
        "total": _sum_orders(valid_orders),
    }


def _build_week_comparison(current_week: dict, previous_week: dict) -> list:
    rows = []
    counts = []
    for index, previous_row in enumerate(previous_week["rows"]):
        current_row = current_week["rows"][index] if index < len(current_week["rows"]) else None
        counts.extend([
            previous_row["count"],
            current_row["count"] if current_row else 0,
        ])
    max_count = max(counts, default=0)
    for index, previous_row in enumerate(previous_week["rows"]):
        current_row = current_week["rows"][index] if index < len(current_week["rows"]) else None
        current_count = current_row["count"] if current_row else 0
        previous_count = previous_row["count"]
        difference = current_count - previous_count
        if difference > 0:
            trend = "up"
            trend_label = f"+{difference}"
        elif difference < 0:
            trend = "down"
            trend_label = str(difference)
        else:
            trend = "same"
            trend_label = "Değişmedi"
        rows.append({
            "current": current_row,
            "previous": previous_row,
            "current_count": current_count,
            "previous_count": previous_count,
            "current_bar": current_count / max_count * 100 if max_count else 0,
            "previous_bar": previous_count / max_count * 100 if max_count else 0,
            "trend": trend,
            "trend_label": trend_label,
        })
    return rows


def _build_heatmap(counts, totals, occurrences, day_names) -> dict:
    """Gün x saat sipariş haritası. Sütunlar siparişlerin görüldüğü saat aralığını kapsar."""
    active_hours = [h for h in range(24) if any(counts[d][h] for d in range(7))]
    if active_hours:
        first, last = min(active_hours), max(active_hours)
    else:
        first, last = 8, 23
    first, last = min(first, 8), max(last, 22)
    hours = list(range(first, last + 1))
    peak = max((counts[d][h] for d in range(7) for h in hours), default=0)
    rows = []
    for d in range(7):
        cells = []
        for h in hours:
            c = counts[d][h]
            weeks = max(1, occurrences[d])
            cells.append({
                "hour": h,
                "count": c,
                "total": totals[d][h],
                "per_week": c / weeks,
                "level": 0 if not c or not peak else min(5, 1 + int(4 * c / peak)),
            })
        rows.append({"name": day_names[d], "short": DAYS_TR_SHORT[d], "cells": cells,
                     "count": sum(counts[d][h] for h in hours)})
    all_count = sum(sum(r) for r in counts)
    morning = sum(counts[d][h] for d in range(7) for h in range(0, 11))
    morning_total = sum(totals[d][h] for d in range(7) for h in range(0, 11))
    best = None
    for d in range(7):
        for h in range(24):
            if counts[d][h] and (best is None or counts[d][h] > best[2]):
                best = (d, h, counts[d][h])
    return {
        "hours": hours,
        "rows": rows,
        "peak": peak,
        "morning_count": morning,
        "morning_total": morning_total,
        "morning_share": (morning * 100.0 / all_count) if all_count else 0.0,
        "best": {"day": day_names[best[0]], "hour": best[1], "count": best[2]} if best else None,
    }


def _build_analytics_summary(orders: list, start_date, end_date) -> dict:
    cancelled = [order for order in orders if _is_cancelled_order(order)]
    refunded = [order for order in orders if _is_refunded_order(order)]
    valid = [order for order in orders if order not in cancelled and order not in refunded]
    day_names = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]
    day_counts = [0] * 7
    day_totals = [0.0] * 7
    day_platforms = [dict() for _ in range(7)]
    hour_counts = [0] * 24
    hour_totals = [0.0] * 24
    heat_counts = [[0] * 24 for _ in range(7)]
    heat_totals = [[0.0] * 24 for _ in range(7)]
    platform_data = {}

    occurrences = [0] * 7
    cursor = start_date
    while cursor <= end_date:
        occurrences[cursor.weekday()] += 1
        cursor += timedelta(days=1)

    for order in valid:
        local_dt = _order_local_datetime(order)
        if not local_dt:
            continue
        weekday = local_dt.weekday()
        hour = local_dt.hour
        amount = float(order.total_price or 0)
        platform_key = order.platform or "unknown"
        day_counts[weekday] += 1
        day_totals[weekday] += amount
        hour_counts[hour] += 1
        hour_totals[hour] += amount
        heat_counts[weekday][hour] += 1
        heat_totals[weekday][hour] += amount
        day_platforms[weekday][platform_key] = day_platforms[weekday].get(platform_key, 0) + 1
        bucket = platform_data.setdefault(platform_key, {"count": 0, "total": 0.0})
        bucket["count"] += 1
        bucket["total"] += amount

    total_days = max(1, (end_date - start_date).days + 1)
    average_order_value = _sum_orders(valid) / len(valid) if valid else 0
    max_day_count = max(day_counts) if day_counts else 0
    max_hour_count = max(hour_counts) if hour_counts else 0
    weekday_rows = []
    for index, name in enumerate(day_names):
        top_platform = max(day_platforms[index], key=day_platforms[index].get) if day_platforms[index] else ""
        weekday_rows.append({
            "name": name,
            "short": DAYS_TR_SHORT[index],
            "count": day_counts[index],
            "total": day_totals[index],
            "occurrences": occurrences[index],
            "average": day_counts[index] / occurrences[index] if occurrences[index] else 0,
            "top_platform": top_platform,
            "top_platform_count": day_platforms[index].get(top_platform, 0),
            "top_platform_average": day_platforms[index].get(top_platform, 0) / occurrences[index] if occurrences[index] else 0,
            "bar": (day_counts[index] / max_day_count * 100) if max_day_count else 0,
        })

    hour_rows = []
    for hour in range(24):
        hour_rows.append({
            "hour": hour,
            "label": f"{hour:02d}:00 - {(hour + 1) % 24:02d}:00",
            "count": hour_counts[hour],
            "total": hour_totals[hour],
            "average": hour_counts[hour] / total_days,
            "bar": (hour_counts[hour] / max_hour_count * 100) if max_hour_count else 0,
        })

    platform_rows = [
        {
            "platform": key,
            "count": value["count"],
            "total": value["total"],
            "average": value["total"] / value["count"] if value["count"] else 0,
            "share": value["count"] / len(valid) * 100 if valid else 0,
        }
        for key, value in sorted(platform_data.items(), key=lambda item: item[1]["count"], reverse=True)
    ]
    best_day = max(weekday_rows, key=lambda row: row["average"], default=None) if max_day_count else None
    best_hour = max(hour_rows, key=lambda row: row["count"], default=None) if max_hour_count else None
    busiest_days = sorted(weekday_rows, key=lambda row: row["average"], reverse=True)

    return {
        "gross_count": len(orders),
        "valid_count": len(valid),
        "valid_total": _sum_orders(valid),
        "cancelled_count": len(cancelled),
        "refunded_count": len(refunded),
        "average_order_value": average_order_value,
        "average_per_day": len(valid) / total_days if total_days else 0,
        "best_day": best_day,
        "best_hour": best_hour,
        "weekday_rows": weekday_rows,
        "hour_rows": hour_rows,
        "heatmap": _build_heatmap(heat_counts, heat_totals, occurrences, day_names),
        "platform_rows": platform_rows,
        "busiest_days": busiest_days[:3],
        "total_days": total_days,
    }


def _apply_report_date_filter(query, start_date, end_date):
    start_dt = TURKEY_TZ.localize(datetime.combine(start_date, datetime.min.time()))
    end_dt = TURKEY_TZ.localize(datetime.combine(end_date + timedelta(days=1), datetime.min.time()))
    return query.filter(
        Order.created_at >= start_dt.astimezone(pytz.utc).replace(tzinfo=None),
        Order.created_at < end_dt.astimezone(pytz.utc).replace(tzinfo=None),
    )


def _parse_date_value(value: str):
    if not value:
        return None
    day = _valid_day(value)
    if not day:
        flash("Tarih alanlarından biri okunamadı.", "warning")
    return day


def _build_report_summary(orders: list) -> dict:
    refunded = [order for order in orders if _is_refunded_order(order)]
    cancelled = [order for order in orders if _is_cancelled_order(order) and order not in refunded]
    valid = [order for order in orders if order not in cancelled and order not in refunded]

    return {
        "gross_count": len(orders),
        "gross_total": _sum_orders(orders),
        "valid_count": len(valid),
        "valid_total": _sum_orders(valid) - sum(amount for _o, amount in claim_refunds(valid, refunded)),
        "cancelled_count": len(cancelled),
        "cancelled_total": _sum_orders(cancelled),
        "refunded_count": len(refunded),
        "refunded_total": _sum_orders(refunded),
        "products": _report_products(valid),
        "platforms": _report_platforms(valid, cancelled, refunded),
    }


def _sum_orders(orders: list) -> float:
    return sum((order.total_price or 0) for order in orders)


def _normalized_status(status: str) -> str:
    return (status or "").replace("_", "").replace("-", "").replace(" ", "").lower()


def _is_cancelled_order(order: Order) -> bool:
    status = order.status or ""
    normalized = _normalized_status(status)
    return (
        status in CANCELLED_STATUSES
        or "cancel" in normalized
        or "iptal" in normalized
        or "reject" in normalized
        or "unsupplied" in normalized
    )


def _is_refunded_order(order: Order) -> bool:
    status = order.status or ""
    normalized = _normalized_status(status)
    return (
        status in REFUNDED_STATUSES
        or "refund" in normalized
        or "iade" in normalized
        or "return" in normalized
    )


def _report_products(orders: list, max_items: int = 15) -> list:
    counts = {}
    for order in orders:
        data = _parse_raw_json(order.raw_json)
        if order.platform == "migros":
            for item in data.get("items") or []:
                name = item.get("name") or "Ürün"
                counts[name] = counts.get(name, 0) + (item.get("amount") or 1)
        elif order.platform == "getir":
            for item in getir.products(data):
                if not isinstance(item, dict):
                    continue
                name = getir.product_name(item)
                counts[name] = counts.get(name, 0) + getir.product_quantity(item)
        elif order.platform == tmp.PLATFORM:
            for line in tmp.lines(data):
                if not isinstance(line, dict):
                    continue
                name = tmp.line_name(line)
                counts[name] = counts.get(name, 0) + tmp.line_quantity(line)
        elif order.platform == hb.PLATFORM:
            for line in hb.lines(data):
                if not isinstance(line, dict):
                    continue
                name = hb.line_name(line)
                counts[name] = counts.get(name, 0) + hb.line_quantity(line)
        elif order.platform == ys.PLATFORM:
            for item in ys.items(data):
                if not isinstance(item, dict):
                    continue
                name = ys.item_name(item)
                counts[name] = counts.get(name, 0) + ys.item_quantity(item)
        elif order.platform == "adisyo":
            for item in data.get("products") or []:
                if isinstance(item, dict) and not item.get("child"):
                    name, qty = str(item.get("name") or "Ürün"), float(item.get("quantity") or 0)
                    counts[name] = counts.get(name, 0) + (int(qty) if qty.is_integer() else qty)
        else:
            for line in data.get("lines") or []:
                if not isinstance(line, dict):
                    continue
                name = tgo.line_name(line) or "Ürün"
                counts[name] = counts.get(name, 0) + tgo._line_quantity(line)
    return [
        {"name": name, "quantity": qty}
        for name, qty in sorted(counts.items(), key=lambda item: item[1], reverse=True)[:max_items]
    ]


def _norm_product(name):
    return " ".join((name or "").casefold().split())


def _product_aliases(user_id):
    """{normalize platform adı: ana ürün adı}"""
    return {a.alias_key: a.canonical_name for a in ProductAlias.query.filter_by(user_id=user_id).all()}


def _cost_product_lines(platform, data, aliases=None):
    """Farklı platform payload'larını maliyet ekranının ortak satırlarına çevirir.
    aliases verilirse eşleştirilmiş ürünler ana adla döner."""
    lines = _raw_cost_product_lines(platform, data)
    if aliases:
        for line in lines:
            canonical = aliases.get(_norm_product(line["name"]))
            if canonical:
                line["name"], line["key"] = canonical, _norm_product(canonical)
    return lines


def _raw_cost_product_lines(platform, data):
    lines = []
    if platform == "migros":
        source = data.get("items") or []
        for item in source:
            if not isinstance(item, dict):
                continue
            qty = float(item.get("amount") or item.get("quantity") or 1)
            name = str(item.get("name") or "Ürün")
            # Migros price is a line total in pennies, not a unit price in TL.
            price = item.get("totalPrice")
            if price is None:
                price = item.get("price")
            if price is not None:
                revenue = _migros_price_amount({"amountAsPenny": price}) or 0.0
                if item.get("totalPrice") is None:
                    revenue *= qty
            else:
                revenue = (_migros_price_amount({"amountAsPenny": item.get("unitPrice")}) or 0.0) * qty
            lines.append({"key": name, "name": name, "quantity": qty, "revenue": revenue})
        # Allocate the authoritative gross order total across products, so paid
        # options are included once. Keep the existing gross-revenue policy.
        total = _migros_price_amount((data.get("prices") or {}).get("total"))
        if lines and total is not None:
            line_total = sum(line["revenue"] for line in lines)
            quantity_total = sum(line["quantity"] for line in lines)
            if line_total > 0:
                for line in lines:
                    line["revenue"] = total * line["revenue"] / line_total
            elif quantity_total > 0:
                for line in lines:
                    line["revenue"] = total * line["quantity"] / quantity_total
    elif platform in (tmp.PLATFORM, hb.PLATFORM):
        source = tmp.lines(data) if platform == tmp.PLATFORM else hb.lines(data)
        getter = tmp if platform == tmp.PLATFORM else hb
        for item in source:
            qty = getter.line_quantity(item)
            name = getter.line_name(item)
            lines.append({"key": str(item.get("barcode") or item.get("id") or name), "name": name,
                          "quantity": qty, "revenue": float(item.get("totalPrice") or item.get("price") or 0) * qty})
    elif platform == "adisyo":
        for item in data.get("products") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "Ürün").strip()
            lines.append({"key": " ".join(name.casefold().split()), "name": name,
                          "quantity": float(item.get("quantity") or 0), "revenue": float(item.get("amount") or 0)})
    elif platform == ys.PLATFORM:
        # Fiyat "pricing" altında satır toplamı olarak gelir (resmi API ve PosEntegra).
        for item in ys.items(data):
            qty = ys.item_quantity(item)
            name = ys.item_name(item)
            revenue = ys.item_price(item)
            if not revenue and (item.get("total_price") or item.get("unit_price")):
                revenue = float(item.get("total_price") or (item.get("unit_price") or 0) * qty)
            lines.append({"key": str(item.get("id") or name), "name": name, "quantity": qty, "revenue": revenue})
        # Satır fiyatı hiç yoksa sipariş toplamını adetlere göre dağıt.
        total = ys.total_price(data)
        if lines and total and not sum(line["revenue"] for line in lines):
            quantity_total = sum(line["quantity"] for line in lines) or 1
            for line in lines:
                line["revenue"] = total * line["quantity"] / quantity_total
    else:
        for item in data.get("lines") or []:
            qty = tgo._line_quantity(item)
            name = tgo.line_name(item) or "Ürün"
            revenue = float(item.get("totalPrice") or item.get("total") or item.get("price") or 0)
            lines.append({"key": str(item.get("barcode") or item.get("productId") or name), "name": name,
                          "quantity": qty, "revenue": revenue if revenue and qty <= 1 else revenue * qty})
    return lines


def _report_platforms(valid: list, cancelled: list, refunded: list) -> list:
    grouped = {}
    for key, orders in (("valid", valid), ("cancelled", cancelled), ("refunded", refunded)):
        for order in orders:
            bucket = grouped.setdefault(order.platform, {
                "platform": order.platform,
                "valid_count": 0,
                "valid_total": 0,
                "cancelled_count": 0,
                "cancelled_total": 0,
                "refunded_count": 0,
                "refunded_total": 0,
            })
            bucket[f"{key}_count"] += 1
            bucket[f"{key}_total"] += order.total_price or 0
    for order, amount in claim_refunds(valid, refunded):
        grouped[order.platform]["valid_total"] -= amount
    return sorted(grouped.values(), key=lambda item: item["valid_total"], reverse=True)


def _order_detail_context(order: Order) -> dict:
    raw = _parse_raw_json(order.raw_json)
    if order.platform == "migros":
        return _migros_detail_context(order, raw)
    if order.platform == "getir":
        return _getir_detail_context(order, raw)
    if order.platform == tmp.PLATFORM:
        return _tmp_detail_context(order, raw)
    if order.platform == hb.PLATFORM:
        return _hb_detail_context(order, raw)
    if order.platform == ys.PLATFORM:
        return _ys_detail_context(order, raw)
    if order.platform in {TGO_FOOD_PLATFORM, TGO_MARKET_PLATFORM}:
        return _tgo_detail_context(order, raw)
    if order.platform == "adisyo":
        return {
            "raw": raw,
            "items": [{"name": ("↳ " if p.get("child") else "") + str(p.get("name") or "Ürün"),
                       "quantity": p.get("quantity"), "price": f"{float(p.get('amount') or 0):.2f} TL",
                       "note": "", "details": [], "options": []}
                      for p in raw.get("products") or [] if isinstance(p, dict)],
            "totals": _generic_detail_totals(order.total_price),
            "customer": "Salon / gel-al",
            "order_created_at": to_local(order.created_at).strftime("%d.%m.%Y %H:%M") if order.created_at else "",
            "store": "Adisyo",
            "source": "Adisyo",
            "delivery": "-",
            "payment": order.payment_type or "-",
            "address": "",
            "address_direction": "",
            "flags": [],
            "order_note": "",
        }
    return {
        "raw": raw,
        "items": [],
        "customer": "-",
        "store": "-",
        "delivery": "-",
        "payment": order.payment_type or "-",
        "address": "",
        "address_direction": "",
        "flags": [],
        "order_note": order.customer_note or "",
    }


def _parse_raw_json(raw_json: str) -> dict:
    if not raw_json:
        return {}
    try:
        data = json.loads(raw_json)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def _tgo_detail_context(order: Order, raw: dict) -> dict:
    payment = raw.get("payment") or {}
    payment_map = {
        "PAY_WITH_CARD": "Online Kart",
        "PAY_WITH_ON_DELIVERY": "Kapıda Ödeme",
        "PAY_WITH_MEAL_CARD": "Yemek Kartı",
    }
    delivery_map = {"GO": "TGo Kuryesi", "STORE": "Restoran Kuryesi"}
    app_raw = (raw.get("userInformation") or {}).get("appName", "")

    return {
        "raw": raw,
        "items": _tgo_detail_items(raw),
        "totals": _generic_detail_totals(order.total_price),
        "customer": _tgo_customer_name(raw) or "-",
        "order_code": _first_text(raw, "orderCode"),
        "store": _first_text(raw, "storeName", "restaurantName", "sellerName") or "-",
        "source": app_raw or order.app_source or "-",
        "delivery": delivery_map.get(raw.get("deliveryType"), raw.get("deliveryType") or "-"),
        "payment": payment_map.get(payment.get("paymentType"), order.payment_type or payment.get("paymentType") or "-"),
        "address": _tgo_address(raw),
        "address_direction": "",
        "flags": [],
        "order_note": raw.get("customerNote") or order.customer_note or "",
    }


def _tgo_detail_items(raw: dict) -> list:
    items = []
    for line in raw.get("lines") or []:
        if not isinstance(line, dict):
            continue
        details = [_display_detail_text(part) for part in tgo._line_detail_parts(line)]
        items.append({
            "name": tgo.line_name(line),
            "quantity": tgo._line_quantity(line),
            "price": _tgo_line_price_text(line),
            "note": "",
            "details": details,
        })
    return items


def _tgo_line_price_text(line: dict) -> str:
    for key in ("totalPrice", "price", "amount", "discountedPrice", "sellingPrice"):
        value = line.get(key)
        if value not in (None, ""):
            try:
                return f"{float(value or 0):.2f} TL"
            except (TypeError, ValueError):
                return str(value)
    return ""


def _generic_detail_totals(total_price) -> dict:
    try:
        total = float(total_price or 0)
    except (TypeError, ValueError):
        total = 0
    if not total:
        return {}
    return {"total": f"{total:.2f} TL", "discount": "", "discounted": f"{total:.2f} TL"}


def _getir_detail_context(order: Order, raw: dict) -> dict:
    return {
        "raw": raw,
        "items": _getir_detail_items(raw),
        "customer": getir.customer_name(raw) or "-",
        "store": getir.restaurant_name(raw) or "-",
        "source": "Getir Yemek",
        "delivery": getir.delivery_label(raw),
        "payment": order.payment_type or getir.payment_label(raw),
        "address": getir.address_text(raw),
        "address_direction": getir.address_direction(raw),
        "flags": [],
        "order_note": getir.customer_note(raw) or order.customer_note or "",
    }


def _getir_detail_items(raw: dict) -> list:
    items = []
    for item in getir.products(raw):
        if not isinstance(item, dict):
            continue
        items.append({
            "name": getir.product_name(item),
            "quantity": getir.product_quantity(item),
            "note": "",
            "details": [_display_detail_text(part) for part in getir.item_detail_parts(item)],
        })
    return items


def _tmp_detail_context(order: Order, raw: dict) -> dict:
    return {
        "raw": raw,
        "items": _tmp_detail_items(raw),
        "customer": tmp.customer_name(raw) or "-",
        "store": _first_text(raw, "supplierName", "sellerName", "storeName") or "-",
        "source": "Trendyol Pazaryeri",
        "delivery": tmp.cargo_label(raw),
        "payment": order.payment_type or "-",
        "address": tmp.address_text(raw),
        "address_direction": "",
        "flags": [],
        "order_note": order.customer_note or "",
    }


def _tmp_detail_items(raw: dict) -> list:
    items = []
    for line in tmp.lines(raw):
        if not isinstance(line, dict):
            continue
        items.append({
            "name": tmp.line_name(line),
            "quantity": tmp.line_quantity(line),
            "note": "",
            "details": tmp.line_details(line),
        })
    return items


def _hb_detail_context(order: Order, raw: dict) -> dict:
    return {
        "raw": raw,
        "items": _hb_detail_items(raw),
        "customer": hb.customer_name(raw) or "-",
        "store": "-",
        "source": "Hepsiburada",
        "delivery": hb.cargo_label(raw),
        "payment": order.payment_type or "Hepsiburada",
        "address": hb.address_text(raw),
        "address_direction": "",
        "flags": [],
        "order_note": order.customer_note or "",
    }


def _hb_detail_items(raw: dict) -> list:
    items = []
    for line in hb.lines(raw):
        if not isinstance(line, dict):
            continue
        items.append({
            "name": hb.line_name(line),
            "quantity": hb.line_quantity(line),
            "note": "",
            "details": hb.line_details(line),
        })
    return items


def _ys_detail_context(order: Order, raw: dict) -> dict:
    customer = ys.customer_name(raw)
    customer_data = raw.get("customer") or {}
    items = []
    for item in ys.items(raw):
        if not isinstance(item, dict):
            continue
        items.append({
            "name": ys.item_name(item),
            "quantity": ys.item_quantity(item),
            "price": ys.item_price_text(item),
            "note": "",
            "details": ys.item_details(item),
            "options": ys.item_options(item),
        })
    return {
        "raw": raw,
        "items": items,
        "totals": _generic_detail_totals(order.total_price),
        "customer": customer,
        "customer_phone": customer_data.get("mobilePhone") or customer_data.get("phone_number") or "",
        "order_created_at": _ys_order_created_at(raw),
        "store": (raw.get("_pe") or {}).get("restaurantName") or (raw.get("platformRestaurant") or {}).get("id") or ys.client(raw).get("name") or "-",
        "source": "Yemeksepeti · PosEntegra" if pe.is_posentegra(raw) else "Yemeksepeti",
        "delivery": ys.delivery_label(raw),
        "payment": order.payment_type or ys.payment_type(raw),
        "address": ys.address_text(raw),
        "address_direction": ys.address_instructions(raw),
        "flags": _ys_flags(raw),
        "order_note": order.customer_note or "",
    }


def _ys_flags(raw: dict) -> list:
    flags = ["Test siparişi - mutfağa hazırlatmayın"] if raw.get("test") else []
    expiry = ys.expiry_text(raw)
    if expiry:
        flags.append(f"Kabul/ret için son saat: {expiry} (sonra Yemeksepeti otomatik iptal eder)")
    if raw.get("preOrder"):
        flags.append("Ön sipariş")
    info = raw.get("_pe") or {}
    if pe.is_posentegra(raw):
        if info.get("doNotKnock"):
            flags.append("Zili çalmayın")
        if info.get("isEcoFriendly"):
            flags.append("Çatal-bıçak / peçete istemiyor")
        if raw.get("isPreorder"):
            flags.append("İleri tarihli sipariş")
    return flags


def _ys_order_created_at(raw: dict) -> str:
    sys_data = raw.get("sys") or {}
    value = str(raw.get("createdAt") or sys_data.get("created_at") or "").strip()
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return value


def _migros_detail_context(order: Order, raw: dict) -> dict:
    ext = raw.get("extendedProperties") or {}
    customer = raw.get("customer") or {}
    address = customer.get("deliveryAddress") or {}
    payment = (raw.get("payment") or {}).get("type") or {}
    provider_map = {"RESTAURANT": "Restoran Kuryesi", "MIGROS": "Migros Kuryesi"}
    flags = []
    if ext.get("ringDoorBell") is False:
        flags.append("Zili çalmayın")
    elif ext.get("ringDoorBell") is True:
        flags.append("Zili çalın")
    if ext.get("contactlessDelivery"):
        flags.append("Temassız teslimat")
    if ext.get("saveGreen"):
        flags.append("Çatal bıçak göndermeyin")

    return {
        "raw": raw,
        "items": _migros_detail_items(raw),
        "totals": _migros_detail_totals(raw),
        "customer": customer.get("fullName") or "-",
        "customer_id": customer.get("id") or raw.get("userId") or raw.get("UserId") or "",
        "customer_phone": customer.get("phoneNumber") or "",
        "order_created_at": _migros_order_created_at(raw),
        "store": (raw.get("store") or {}).get("name") or "-",
        "source": "Migros Yemek",
        "delivery": provider_map.get(raw.get("deliveryProvider"), raw.get("deliveryProvider") or "-"),
        "payment": (migros.payment_label(raw) if (payment.get("description") or payment.get("name"))
                    else order.payment_type or "-"),
        "address": address.get("detail") or "",
        "address_direction": address.get("direction") or "",
        "flags": flags,
        "order_note": ext.get("orderNote") or order.customer_note or "",
    }


def _migros_detail_items(raw: dict) -> list:
    items = []
    for item in raw.get("items") or []:
        if not isinstance(item, dict):
            continue
        options = _migros_detail_options(item.get("options") or [])
        items.append({
            "name": item.get("name") or "?",
            "quantity": item.get("amount") or 1,
            "price": item.get("priceText") or _migros_penny_text(item.get("price")),
            "note": item.get("note") or "",
            "details": [] if options else [_display_detail_text(part) for part in migros._item_detail_parts(item)],
            "options": options,
        })
    return items


def _migros_detail_options(options: list) -> list:
    rows = []
    for option in options or []:
        if not isinstance(option, dict):
            continue
        name = option.get("itemNames") or option.get("headerName") or "-"
        header = option.get("headerName") or ""
        excluded = bool(option.get("excluded"))
        label = f"Çıkarılacak: {name}" if excluded else (f"{header}: {name}" if header and header != name else name)
        rows.append({
            "label": _display_detail_text(label),
            "name": name,
            "header": header,
            "quantity": option.get("quantity") or 1,
            "price": option.get("primaryDiscountedPriceText") or option.get("primaryPriceText") or _migros_penny_text(option.get("primaryDiscountedPrice") or option.get("primaryPrice")),
            "excluded": excluded,
            "children": _migros_detail_options(option.get("subOptions") or []),
        })
    return rows


def _migros_detail_totals(raw: dict) -> dict:
    prices = raw.get("prices") or {}
    total_text = _migros_price_text(prices.get("total"))
    discounted_text = (
        _migros_price_text(prices.get("discounted"))
        or _migros_price_text(prices.get("migrosDiscounted"))
        or _migros_price_text(prices.get("restaurantDiscounted"))
    )
    total_amount = _migros_price_amount(prices.get("total"))
    discounted_amount = (
        _migros_price_amount(prices.get("discounted"))
        or _migros_price_amount(prices.get("migrosDiscounted"))
        or _migros_price_amount(prices.get("restaurantDiscounted"))
    )
    discount_text = ""
    if total_amount is not None and discounted_amount is not None:
        discount_text = _migros_lira_text(max(0, total_amount - discounted_amount))
    return {
        "total": total_text,
        "discount": discount_text,
        "discounted": discounted_text or total_text,
    }


def _migros_price_text(node) -> str:
    if not isinstance(node, dict):
        return ""
    return node.get("text") or _migros_penny_text(node.get("amountAsPenny"))


def _migros_price_amount(node):
    if not isinstance(node, dict) or node.get("amountAsPenny") is None:
        return None
    try:
        return int(node.get("amountAsPenny") or 0) / 100
    except (TypeError, ValueError):
        return None


def _migros_lira_text(value: float) -> str:
    return f"{value:,.2f} TL".replace(",", "X").replace(".", ",").replace("X", ".")


def _migros_penny_text(value) -> str:
    try:
        amount = int(value or 0) / 100
    except (TypeError, ValueError):
        return ""
    return f"{amount:.2f} TL"


def _migros_order_created_at(raw: dict) -> str:
    created_ms = ((raw.get("log") or {}).get("createdAsMs"))
    if not created_ms:
        return ""
    try:
        dt = datetime.fromtimestamp(int(created_ms) / 1000, tz=pytz.utc).astimezone(TURKEY_TZ)
        return dt.strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError, OSError):
        return ""


def _migros_user_id(raw: dict):
    return (raw.get("customer") or {}).get("id") or raw.get("userId") or raw.get("UserId")


def _display_detail_text(value: str) -> str:
    replacements = {
        "Cikarilacak": "Çıkarılacak",
        "Urun notu": "Ürün notu",
        "Ozel not": "Özel not",
        "Siparis notu": "Sipariş notu",
    }
    text = value or ""
    for old, new in replacements.items():
        text = text.replace(old, new)
    return text


def _first_text(data: dict, *keys) -> str:
    for key in keys:
        value = data.get(key)
        if value:
            return str(value).strip()
    return ""


def _tgo_customer_name(raw: dict) -> str:
    """Trendyol Go siparişinde müşteri adı farklı yerlerde gelebiliyor: hepsine bakar."""
    name = _first_text(raw, "customerName", "customerFullName", "fullName")
    if name:
        return name
    joined = " ".join(p for p in (_first_text(raw, "customerFirstName"), _first_text(raw, "customerLastName")) if p)
    if joined:
        return joined
    for key in ("customer", "address", "deliveryAddress", "shipmentAddress", "user", "userInformation"):
        block = raw.get(key)
        if not isinstance(block, dict):
            continue
        name = _first_text(block, "fullName", "name", "customerName")
        if name:
            return name
        joined = " ".join(p for p in (_first_text(block, "firstName", "name"), _first_text(block, "lastName", "surname")) if p)
        if joined:
            return joined
    return ""


def _tgo_address(raw: dict) -> str:
    address = raw.get("address") or raw.get("deliveryAddress") or {}
    if isinstance(address, str):
        return address
    if not isinstance(address, dict):
        return ""
    for key in ("fullAddress", "address", "detail", "description"):
        if address.get(key):
            return str(address[key]).strip()
    parts = [address.get(k) for k in ("neighborhood", "street", "buildingNo", "floor", "doorNumber", "district", "city")]
    return " ".join(str(part).strip() for part in parts if part)


# ── Profil ──────────────────────────────────────────────────────────────────

@dashboard_bp.route("/profil", methods=["GET", "POST"])
@login_required
def profile():
    sound_options = ORDER_POPUP_SOUND_OPTIONS
    receipt_width_options = RECEIPT_WIDTH_OPTIONS
    if request.method == "POST":
        name       = request.form.get("name", "").strip()
        current_pw = request.form.get("current_password", "")
        new_pw     = request.form.get("new_password", "")
        confirm_pw = request.form.get("confirm_password", "")

        if name:
            current_user.name = name

        # Bildirim kanalı + WhatsApp numarası
        channel = request.form.get("notification_channel", "").strip()
        if not _can_use_whatsapp() and channel in ("whatsapp", "both"):
            current_user.notification_channel = "telegram"
            flash("WhatsApp bildirimleri Pro planda kullanılabilir. Ücretsiz planda Telegram açık kalır.", "warning")
        elif channel in ("telegram", "whatsapp", "both"):
            current_user.notification_channel = channel
        wa_number = request.form.get("whatsapp_number", "").strip()
        current_user.whatsapp_number = wa_number or None
        popup_sound = request.form.get("order_popup_sound", "classic").strip()
        if popup_sound not in {value for value, _ in sound_options}:
            popup_sound = "classic"
        current_user.order_popup_sound_enabled = "order_popup_sound_enabled" in request.form
        current_user.order_popup_sound = popup_sound
        receipt_width = request.form.get("receipt_width", "80mm").strip()
        if receipt_width not in {value for value, _ in receipt_width_options}:
            receipt_width = "80mm"
        current_user.receipt_width = receipt_width
        footer = "\n".join(" ".join(line.split()) for line in (request.form.get("receipt_footer") or "").splitlines())
        current_user.receipt_footer = footer.strip()[:300] or None

        if current_pw or new_pw:
            if not current_user.check_password(current_pw):
                flash("Mevcut şifre hatalı.", "danger")
                return render_template("dashboard/profile.html", sound_options=sound_options, receipt_width_options=receipt_width_options)
            if new_pw != confirm_pw:
                flash("Yeni şifreler eşleşmiyor.", "danger")
                return render_template("dashboard/profile.html", sound_options=sound_options, receipt_width_options=receipt_width_options)
            if len(new_pw) < 8:
                flash("Şifre en az 8 karakter olmalı.", "danger")
                return render_template("dashboard/profile.html", sound_options=sound_options, receipt_width_options=receipt_width_options)
            current_user.set_password(new_pw)

        db.session.commit()
        flash("Profil güncellendi.", "success")

    return render_template("dashboard/profile.html", sound_options=sound_options, receipt_width_options=receipt_width_options)


@dashboard_bp.route("/test-bildirim", methods=["POST"])
@login_required
def send_test_notification():
    """Seçili kanala test bildirimi gönderir. WhatsApp'ta önce onaylı şablonu dener,
    olmazsa (24s müşteri penceresi açıksa) serbest metne düşer — böylece şablon onayı
    beklenmeden de test edilebilir."""
    from notifications import whatsapp, telegram as tg
    cfg = current_app.config
    _force_free_notification_channel()
    db.session.commit()
    ch = (current_user.notification_channel or "telegram").lower()
    tg_text = "🔔 <b>Test bildirimi</b>\nBildirimlerin çalışıyor! 🎉\n— SiparişGeldi"
    wa_text = "🔔 Test bildirimi — bildirimlerin çalışıyor! 🎉 (SiparişGeldi)"
    results = []

    if ch in ("telegram", "both"):
        if current_user.telegram_chat_id and cfg.get("TELEGRAM_BOT_TOKEN"):
            ok = tg.send_message(cfg["TELEGRAM_BOT_TOKEN"], current_user.telegram_chat_id, tg_text)
            results.append("Telegram ✅" if ok else "Telegram ❌")
        else:
            results.append("Telegram ⏭ (bağlı değil)")

    if ch in ("whatsapp", "both"):
        tok  = cfg.get("WHATSAPP_ACCESS_TOKEN")
        pnid = cfg.get("WHATSAPP_PHONE_NUMBER_ID")
        num  = current_user.whatsapp_number
        if tok and pnid and num:
            ver = cfg.get("WHATSAPP_API_VERSION", "v21.0")
            ok, err = whatsapp.send_template(
                num, cfg.get("WHATSAPP_TEMPLATE_NAME", "siparis_bildirim"),
                cfg.get("WHATSAPP_TEMPLATE_LANG", "tr"),
                ["Test bildirimi", "TEST-001", "Örnek ürün x1", "0,00 ₺"], tok, pnid, ver)
            if ok:
                record_whatsapp_result(
                    current_user,
                    "accepted",
                    message_id=err if isinstance(err, str) and err.startswith("wamid.") else None,
                )
                results.append("WhatsApp ✅ (şablon)")
            else:
                ok2, err2 = whatsapp.send_text(num, wa_text, tok, pnid, ver)
                if ok2:
                    record_whatsapp_result(
                        current_user,
                        "accepted",
                        message_id=err2 if isinstance(err2, str) and err2.startswith("wamid.") else None,
                    )
                    results.append("WhatsApp ✅ (serbest metin)")
                else:
                    record_whatsapp_result(
                        current_user,
                        "failed",
                        error=f"{err or 'Şablon hatası'} | Serbest metin: {err2}",
                    )
                    results.append(f"WhatsApp ❌ ({err or err2})")
        else:
            record_whatsapp_result(
                current_user,
                "skipped",
                error="WhatsApp numarası veya credential eksik",
            )
            results.append("WhatsApp ⏭ (numara/credential eksik)")

    flash("Test sonucu: " + (" · ".join(results) if results else "kanal ayarlı değil"), "info")
    return redirect(url_for("dashboard.profile"))


# ── Ürünü tüm platformlarda tek tıkla aç/kapat ─────────────────────────────

AVAILABILITY_PLATFORMS = [
    ("trendyolgo", "Trendyol Go"),
    ("qr", "QR menü"),
    ("yemeksepeti", "Yemeksepeti"),
    ("migros", "Migros Yemek"),
]


def _avail_anchor(key):
    import hashlib
    return "u-" + hashlib.md5(key.encode()).hexdigest()[:8]


def _tgo_menu_integration(user_id):
    intg = Integration.query.filter_by(user_id=user_id, platform=TGO_FOOD_PLATFORM, is_active=True).first()
    if intg and intg.tgo_supplier_id and intg.tgo_store_id and intg.tgo_api_key and intg.tgo_api_secret:
        return intg
    return None


def _migros_menu_integration(user_id):
    intg = Integration.query.filter_by(user_id=user_id, platform="migros", is_active=True).first()
    secret = current_app.config.get("MIGROS_SECRET_KEY", "")
    if intg and intg.migros_api_key and intg.migros_store_id and intg.migros_group_id and secret:
        return intg, secret
    return None, secret


def _availability_rows(user_id):
    """Platform ürünlerini (eşleştirmeler dahil) tek ürün satırlarında toplar."""
    from models import MenuItem
    aliases = _product_aliases(user_id)
    rows, errors = {}, []

    def row_for(name):
        canonical = aliases.get(_norm_product(name)) or name
        key = _norm_product(canonical)
        return rows.setdefault(key, {"key": key, "name": canonical, "trendyolgo": [], "migros": [], "qr": []})

    intg = _tgo_menu_integration(user_id)
    if intg:
        try:
            for p in tgo.get_meal_products(intg.tgo_supplier_id, intg.tgo_store_id,
                                           intg.tgo_api_key, intg.tgo_api_secret):
                if p["name"]:
                    row_for(p["name"])["trendyolgo"].append({"id": p["id"], "on": p["status"] == "ACTIVE",
                                                             "name": p["name"]})
        except Exception as e:
            errors.append(f"Trendyol Go menüsü alınamadı: {e}")
    mig, secret = _migros_menu_integration(user_id)
    if mig:
        try:
            for p in migros.get_store_menu_products(mig.migros_store_id, mig.migros_group_id,
                                                    mig.migros_api_key, secret):
                if p["name"]:
                    row_for(p["name"])["migros"].append({"id": p["id"], "on": p["status"] == "ACTIVE",
                                                         "name": p["name"]})
        except Exception as e:
            errors.append(f"Migros Yemek menüsü alınamadı: {e}")
    for item in MenuItem.query.filter_by(user_id=user_id, is_active=True).all():
        row_for(item.name)["qr"].append({"id": item.id, "on": bool(item.is_available), "name": item.name})
    linked = {_norm_product(c) for c in aliases.values()}
    out = sorted(rows.values(), key=lambda r: r["name"].casefold())
    for r in out:
        states = [x["on"] for plat in ("trendyolgo", "migros", "qr") for x in r[plat]]
        r["any_on"] = any(states)
        r["all_off"] = bool(states) and not any(states)
        r["any_off"] = bool(states) and not all(states)
        r["merged"] = r["key"] in linked
        r["platforms"] = [plat for plat in ("trendyolgo", "migros", "qr") if r[plat]]
    return out, intg, mig, secret, errors


def _price_compare_rows(user_id):
    """Trendyol / Migros canlı menü fiyatları + Yemeksepeti son satış fiyatları."""
    import price_check
    aliases = _product_aliases(user_id)
    errors, tgo_products, migros_products = [], None, None
    intg = _tgo_menu_integration(user_id)
    if intg:
        try:
            tgo_products = tgo.get_meal_products(intg.tgo_supplier_id, intg.tgo_store_id,
                                                 intg.tgo_api_key, intg.tgo_api_secret)
        except Exception as e:
            errors.append(f"Trendyol Go menüsü alınamadı: {e}")
    mig, secret = _migros_menu_integration(user_id)
    if mig:
        try:
            migros_products = migros.get_store_menu_products(mig.migros_store_id, mig.migros_group_id,
                                                             mig.migros_api_key, secret)
            if migros_products and not any(p.get("price") for p in migros_products):
                keys = next((p.get("raw_keys") for p in migros_products if p.get("raw_keys")), None) or []
                errors.append("Migros menüsünde fiyat alanı okunamadı; Migros fiyatları gösterilemiyor. "
                              f"(alanlar: {', '.join(map(str, keys))[:300]})")
        except Exception as e:
            errors.append(f"Migros Yemek menüsü alınamadı: {e}")
    ys_prices = price_check.ys_recent_prices(price_check.ys_orders_since(user_id), aliases)
    rows = price_check.build_rows(tgo_products, migros_products, ys_prices, aliases)
    sources = {"trendyolgo": tgo_products is not None, "migros": migros_products is not None,
               "yemeksepeti": bool(ys_prices)}
    return rows, sources, errors


def _review_error_text(e) -> str:
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status == 403:
        return ("Trendyol bu restoran için yorum servisine izin vermiyor (Uber Eats geçişindeki restoranlarda kapalı). "
                "Yorumları şimdilik Trendyol panelinden cevaplayın.")
    return f"Trendyol yorum servisi yanıt vermedi: {e}"


@dashboard_bp.route("/yorumlar", methods=["GET", "POST"])
@login_required
def reviews_page():
    """Trendyol Go Yemek yorumları: düşük puanlılar ve cevapsızlar öne, taslak cevapla tek tık gönderim."""
    import reviews as rv
    from models import PlatformReview
    view = request.values.get("goster", "cevapsiz")
    intg = _tgo_menu_integration(current_user.id)
    if request.method == "POST":
        action = request.form.get("action")
        if not intg:
            flash("Önce Trendyol Go entegrasyonunu bağlayın.", "warning")
        elif action == "sync":
            try:
                new = rv.sync_trendyol(intg)
                flash(f"Yorumlar güncellendi · {len(new)} yeni yorum.", "success")
            except Exception as e:
                db.session.rollback()
                flash(_review_error_text(e), "warning")
        elif action == "answer":
            review = PlatformReview.query.filter_by(id=request.form.get("id", type=int), user_id=current_user.id).first()
            text = (request.form.get("text") or "").strip()
            if not review or not text:
                flash("Cevap metni boş olamaz.", "warning")
            elif review.answer_status in ("APPROVED", "WAITING_FOR_APPROVE"):
                flash("Bu yoruma zaten cevap verilmiş.", "info")
            else:
                try:
                    tgo.answer_review(intg.tgo_supplier_id, intg.tgo_store_id, intg.tgo_api_key, intg.tgo_api_secret,
                                      review.review_id, text[:500])
                    review.answer_text = text[:500]
                    review.answer_status = "WAITING_FOR_APPROVE"
                    review.answer_reject_reason = None
                    review.answered_at = datetime.utcnow()
                    db.session.commit()
                    flash("Cevap gönderildi; Trendyol onayından sonra yayınlanır.", "success")
                except Exception as e:
                    db.session.rollback()
                    flash(_review_error_text(e), "warning")
        return redirect(url_for("dashboard.reviews_page", goster=view))

    base = PlatformReview.query.filter_by(user_id=current_user.id)
    all_rows = base.order_by(PlatformReview.reviewed_at.desc().nullslast()).limit(300).all()
    unanswered = [r for r in all_rows if r.comment and r.answer_status not in ("APPROVED", "WAITING_FOR_APPROVE")]
    low = [r for r in all_rows if rv.is_low(r)]
    shown = {"cevapsiz": unanswered, "dusuk": low}.get(view, all_rows)
    rated = [r.rating for r in all_rows if r.rating is not None]
    return render_template(
        "dashboard/reviews.html",
        rows=shown,
        drafts={r.id: rv.draft_answer(r, current_user) for r in shown
                if r.answer_status not in ("APPROVED", "WAITING_FOR_APPROVE")},
        counts={"cevapsiz": len(unanswered), "dusuk": len(low), "tumu": len(all_rows)},
        average=(sum(rated) / len(rated)) if rated else None,
        view=view,
        connected=bool(intg),
    )


@dashboard_bp.route("/fiyat-karsilastirma")
@login_required
def price_compare():
    """Aynı ürünün platformlardaki fiyatlarını yan yana gösterir; farklı olanları öne çıkarır."""
    import price_check
    rows, sources, errors = _price_compare_rows(current_user.id)
    view = request.args.get("goster", "farkli")
    q = (request.args.get("q") or "").strip()
    shown = rows
    if view == "farkli":
        shown = [r for r in rows if r["status"] == "farkli"]
    elif view == "ustu-cizili":
        shown = [r for r in rows if r["strike"]]
    if q:
        shown = [r for r in shown if q.casefold() in r["name"].casefold()]
    return render_template(
        "dashboard/price_compare.html",
        rows=shown,
        counts=price_check.summary(rows),
        sources=sources,
        errors=errors,
        view=view,
        q=q,
        platforms=price_check.PLATFORMS,
        labels=price_check.PLATFORM_LABELS,
    )


@dashboard_bp.route("/urun-durumu", methods=["GET", "POST"])
@login_required
def product_availability():
    """Bir ürünü (ör. Sahlep bitti) bağlı tüm platformlarda tek tıkla satışa kapat/aç."""
    from models import MenuItem
    if request.method == "POST" and request.form.get("action") == "merge":
        selected = [n.strip()[:180] for n in request.form.getlist("names") if n.strip()]
        msg = _merge_product_names(current_user.id, selected, request.form.get("canonical"))
        flash(msg or "Eşleştirmek için en az iki ürün seç.", "success" if msg else "warning")
        return redirect(url_for("dashboard.product_availability", q=request.form.get("q", "")))
    if request.method == "POST" and request.form.get("action") == "split":
        key = (request.form.get("key") or "").strip()
        links = [a for a in ProductAlias.query.filter_by(user_id=current_user.id).all()
                 if _norm_product(a.canonical_name) == key]
        for a in links:
            db.session.delete(a)
        db.session.commit()
        flash(f"{len(links)} eşleşme kaldırıldı; ürünler ayrı satırlarda görünecek." if links
              else "Bu satırda kaldırılacak eşleşme yok.", "success" if links else "info")
        return redirect(url_for("dashboard.product_availability", q=request.form.get("q", "")))
    if request.method == "POST" and request.form.get("action") == "qr-sync":
        rows, _intg, _mig, _secret, _errors = _availability_rows(current_user.id)
        closed = 0
        for r in _qr_out_of_sync(rows):
            for item in r["qr"]:
                obj = MenuItem.query.filter_by(id=item["id"], user_id=current_user.id).first()
                if obj and obj.is_available:
                    obj.is_available = False
                    closed += 1
        db.session.commit()
        flash(f"QR menüde {closed} ürün kapatıldı; artık platformlarla aynı." if closed
              else "QR menü zaten platformlarla aynı.", "success" if closed else "info")
        return redirect(url_for("dashboard.product_availability"))
    if request.method == "POST":
        key = (request.form.get("key") or "").strip()
        action = request.form.get("action")
        if action not in ("open", "close"):
            flash("İşlem anlaşılamadı; sayfayı yenileyip tekrar dene.", "warning")
            return redirect(url_for("dashboard.product_availability", q=request.form.get("q", "")))
        turn_on = action == "open"
        q = request.form.get("q", "")
        rows, intg, mig, secret, errors = _availability_rows(current_user.id)
        row = next((r for r in rows if r["key"] == key), None)
        if not row:
            flash("Ürün bulunamadı; sayfayı yenileyip tekrar dene.", "warning")
            return redirect(url_for("dashboard.product_availability", q=q))
        done, failed = [], []
        # only=migros gibi: yalnız o platformda aç/kapat (diğer bağlı platformlara dokunma)
        only = request.form.get("only") or ""
        if only:
            for plat in ("trendyolgo", "migros", "qr"):
                if plat != only:
                    row = dict(row, **{plat: []})
        for p in row["trendyolgo"]:
            if p["on"] == turn_on:
                continue
            try:
                tgo.set_meal_product_status(intg.tgo_supplier_id, intg.tgo_store_id,
                                            intg.tgo_api_key, intg.tgo_api_secret, p["id"], turn_on)
                done.append("Trendyol Go")
            except Exception as e:
                failed.append(f"Trendyol Go ({e})"[:160])
        for p in row["migros"]:
            if p["on"] == turn_on:
                continue
            try:
                migros.set_product_status(mig.migros_store_id, p["id"], turn_on, mig.migros_api_key, secret)
                done.append("Migros Yemek")
            except Exception as e:
                failed.append(f"Migros Yemek ({e})"[:160])
        changed_qr = False
        for item in row["qr"]:
            obj = MenuItem.query.filter_by(id=item["id"], user_id=current_user.id).first()
            if obj and bool(obj.is_available) != turn_on:
                obj.is_available = turn_on
                changed_qr = True
        if changed_qr:
            db.session.commit()
            done.append("QR menü")
        verb = "satışa açıldı" if turn_on else "satışa kapatıldı"
        if done:
            flash(f"{row['name']} {verb}: {', '.join(sorted(set(done)))}.", "success")
        elif not failed:
            flash(f"{row['name']} zaten {'açık' if turn_on else 'kapalı'}.", "info")
        if failed:
            flash("Gönderilemeyenler: " + "; ".join(failed), "danger")
        return redirect(url_for("dashboard.product_availability", q=q) + "#" + _avail_anchor(key))

    rows, intg, mig, _secret, errors = _availability_rows(current_user.id)
    for msg in errors:
        flash(msg, "warning")
    for r in rows:
        r["anchor"] = _avail_anchor(r["key"])
    # Öneri: tek platformda duran ve adı başka bir satıra çok benzeyen ürünler
    single = [r["name"] for r in rows if len(r["platforms"]) == 1]
    suggestions = alias_suggestions(single)[:20] if single else []
    has_ys = Integration.query.filter_by(user_id=current_user.id, platform="yemeksepeti", is_active=True).first() is not None
    return render_template("dashboard/product_availability.html", rows=rows, tgo_ready=bool(intg),
                           qr_out_of_sync=_qr_out_of_sync(rows),
                           migros_ready=bool(mig), has_ys=has_ys, q=request.args.get("q", ""),
                           suggestions=suggestions, row_platforms={r["name"]: r["platforms"] for r in rows})


def _qr_out_of_sync(rows):
    """Tüm bağlı platformlarda kapalı olduğu halde QR menüde açık duran ürünler
    (ör. Trendyol/Migros panelinden doğrudan kapatılanlar)."""
    out = []
    for r in rows:
        platform_items = r["trendyolgo"] + r["migros"]
        if platform_items and not any(x["on"] for x in platform_items) and any(x["on"] for x in r["qr"]):
            out.append(r)
    return out


# ── Platform eşleştirme: Trendyol Go | Yemeksepeti | Migros yan yana ──────

MATCH_COLUMNS = [("trendyolgo", "Trendyol Go"), ("yemeksepeti", "Yemeksepeti"), ("migros", "Migros Yemek"), ("qr", "QR menü")]


def _platform_catalog(user_id):
    """Her platformun ürün adları: {platform: [{name, on}]}, hata listesi ve kaynak notu."""
    from models import MenuItem
    catalog = {key: {} for key, _ in MATCH_COLUMNS}
    errors, notes, prices = [], {}, {}
    intg = _tgo_menu_integration(user_id)
    if intg:
        try:
            for p in tgo.get_meal_products(intg.tgo_supplier_id, intg.tgo_store_id, intg.tgo_api_key, intg.tgo_api_secret):
                if p["name"]:
                    catalog["trendyolgo"].setdefault(p["name"], p["status"] == "ACTIVE")
                    prices.setdefault(("trendyolgo", p["name"]), p.get("price"))
        except Exception as e:
            errors.append(f"Trendyol Go menüsü alınamadı: {e}")
    else:
        notes["trendyolgo"] = "Trendyol Go bağlı değil."
    mig, secret = _migros_menu_integration(user_id)
    if mig:
        try:
            for p in migros.get_store_menu_products(mig.migros_store_id, mig.migros_group_id, mig.migros_api_key, secret):
                if p["name"]:
                    catalog["migros"].setdefault(p["name"], p["status"] == "ACTIVE")
                    prices.setdefault(("migros", p["name"]), p.get("price"))
        except Exception as e:
            errors.append(f"Migros Yemek menüsü alınamadı: {e}")
    else:
        notes["migros"] = "Migros Yemek bağlı değil."
    # Yemeksepeti menü servisi Delivery Hero onayıyla açılacak; şimdilik son 6 ayın siparişlerindeki ürün adları.
    since = datetime.utcnow() - timedelta(days=180)
    for order in Order.query.filter(Order.user_id == user_id, Order.platform == ys.PLATFORM,
                                    Order.created_at >= since).all():
        for item in _raw_cost_product_lines(order.platform, _parse_raw_json(order.raw_json)):
            if item.get("name"):
                catalog["yemeksepeti"].setdefault(item["name"].strip(), None)
    notes["yemeksepeti"] = "Son 6 ayın siparişlerinden (menü servisi Delivery Hero onayıyla gelecek)."
    for item in MenuItem.query.filter_by(user_id=user_id, is_active=True).all():
        catalog["qr"].setdefault(item.name, bool(item.is_available))
        prices.setdefault(("qr", item.name), item.price)
    out = {k: sorted(({"name": n, "on": on, "price": prices.get((k, n))} for n, on in v.items()),
                     key=lambda x: x["name"].casefold())
           for k, v in catalog.items()}
    return out, errors, notes


@dashboard_bp.route("/platform-eslestirme", methods=["GET", "POST"])
@login_required
def platform_matching():
    """Platformlardaki aynı ürünü seçip tek bir ad altında bağlama."""
    if request.method == "POST":
        action = request.form.get("action")
        if action == "unlink":
            row = ProductAlias.query.filter_by(user_id=current_user.id, id=request.form.get("alias_id", type=int)).first()
            if row:
                db.session.delete(row)
                db.session.commit()
                flash(f"“{row.alias_name}” bağlantısı kaldırıldı.", "success")
            return redirect(url_for("dashboard.platform_matching"))
        if action == "bulk":
            # Öneriler: işaretli her öneri kendi adıyla bağlanır.
            done = 0
            for idx in request.form.getlist("pick"):
                names = [n.strip()[:180] for n in request.form.getlist(f"names_{idx}") if n.strip()]
                canonical = (request.form.get(f"canonical_{idx}") or "").strip()[:180]
                if not canonical or not names:
                    continue
                if _norm_product(canonical) not in {_norm_product(n) for n in names}:
                    names.append(canonical)
                if _merge_product_names(current_user.id, names, canonical):
                    done += 1
            flash(f"{done} öneri bağlandı." if done else "Bağlanacak öneri seçilmedi.", "success" if done else "warning")
            return redirect(url_for("dashboard.platform_matching"))
        if action == "detach":
            # Grubun adıyla aynı adı taşıyan ürünü gruptan çıkar: kalan ürünler, içlerinden birinin adıyla grup olarak kalır.
            group = (request.form.get("group") or "").strip()
            rows = sorted((a for a in ProductAlias.query.filter_by(user_id=current_user.id).all()
                           if _norm_product(a.canonical_name) == _norm_product(group)),
                          key=lambda a: a.alias_name.casefold())
            if len(rows) <= 1:
                for a in rows:
                    db.session.delete(a)
                db.session.commit()
                flash(f"“{group}” gruptan çıkarıldı; grupta başka ürün kalmadığı için grup kaldırıldı.", "success")
            else:
                head = rows[0]
                new_name = head.alias_name
                db.session.delete(head)
                for a in rows[1:]:
                    a.canonical_name = new_name
                db.session.commit()
                flash(f"“{group}” gruptan çıkarıldı. Kalan ürünler “{new_name}” adıyla bağlı; adı istersen değiştirebilirsin.", "success")
            return redirect(url_for("dashboard.platform_matching"))
        if action == "rename":
            old = (request.form.get("old") or "").strip()
            new = (request.form.get("new") or "").strip()[:180]
            rows = [a for a in ProductAlias.query.filter_by(user_id=current_user.id).all()
                    if _norm_product(a.canonical_name) == _norm_product(old)]
            if new and not rows and old and _norm_product(new) != _norm_product(old):
                # Adı her platformda aynı olan (kendiliğinden bağlı) ürünün görünen adını değiştir.
                db.session.add(ProductAlias(user_id=current_user.id, alias_key=_norm_product(old),
                                            alias_name=old, canonical_name=new))
                db.session.commit()
                flash(f"“{old}” adı “{new}” olarak değişti.", "success")
            elif new and rows:
                for a in rows:
                    a.canonical_name = new
                # Grubun eski adını taşıyan platform ürünleri de grupta kalsın (ör. platform adı onay beklerken).
                old_key = _norm_product(old)
                if old_key != _norm_product(new) and not any(a.alias_key == old_key for a in rows):
                    clash = ProductAlias.query.filter_by(user_id=current_user.id, alias_key=old_key).first()
                    if clash:
                        clash.canonical_name = new
                    else:
                        db.session.add(ProductAlias(user_id=current_user.id, alias_key=old_key,
                                                    alias_name=old, canonical_name=new))
                db.session.commit()
                flash(f"“{old}” adı “{new}” olarak değişti.", "success")
            return redirect(url_for("dashboard.platform_matching"))
        selected = [n.strip()[:180] for n in request.form.getlist("names") if n.strip()]
        canonical = (request.form.get("canonical") or "").strip()[:180]
        if not canonical:
            flash("Ürünlerin hangi adla görüneceğini yaz.", "warning")
            return redirect(url_for("dashboard.platform_matching"))
        # Var olan bir grubun adı yazıldıysa (büyük/küçük harf farkıyla) o grubun yazımını kullan.
        same = next((a.canonical_name for a in ProductAlias.query.filter_by(user_id=current_user.id).all()
                     if _norm_product(a.canonical_name) == _norm_product(canonical)), None)
        canonical = same or canonical
        # Ana ad seçilenlerden biri değilse tek ürün seçilse de bağlanabilir.
        if _norm_product(canonical) not in {_norm_product(n) for n in selected} and selected:
            selected = selected + [canonical]
        if selected and len({_norm_product(n) for n in selected}) == 1:
            flash(f"“{canonical}” adı her platformda aynı olduğu için bu ürünler zaten bağlı; Bağlı ürünler listesinde görünür.", "info")
            return redirect(url_for("dashboard.platform_matching"))
        msg = _merge_product_names(current_user.id, selected, canonical)
        flash(msg.replace("birleştirildi", "bağlandı") if msg else "En az bir ürün seç.", "success" if msg else "warning")
        return redirect(url_for("dashboard.platform_matching"))

    catalog, errors, notes = _platform_catalog(current_user.id)
    for msg in errors:
        flash(msg, "warning")
    aliases = ProductAlias.query.filter_by(user_id=current_user.id).order_by(ProductAlias.canonical_name).all()
    where = {}
    for plat, items in catalog.items():
        for it in items:
            where.setdefault(_norm_product(it["name"]), []).append(plat)
    groups = {}
    for a in aliases:
        g = groups.setdefault(_norm_product(a.canonical_name), {"name": a.canonical_name, "items": []})
        g["items"].append({"id": a.id, "name": a.alias_name, "platforms": where.get(a.alias_key, [])})
    # Grubun adıyla birebir aynı adı taşıyan platform ürünleri de bu grupta (eşleştirme gerekmeden).
    for key, g in groups.items():
        if where.get(key):
            g["items"].insert(0, {"id": None, "name": g["name"], "platforms": where[key]})
    # Hiç eşleştirme yapılmadan, adı birden çok platformda birebir aynı olan ürünler de bağlı sayılır.
    shown = {}
    for plat, items in catalog.items():
        for it in items:
            shown.setdefault(_norm_product(it["name"]), it["name"])
    alias_keys_all = {a.alias_key for a in aliases}
    for key, plats in where.items():
        if key in groups or key in alias_keys_all or len(set(plats)) < 2:
            continue
        groups[key] = {"name": shown[key], "items": [{"id": None, "name": shown[key], "platforms": sorted(set(plats))}],
                       "auto": True}
    # Her platform ürünü ayrı rozet; platform sırasına göre, eksik platformlar ayrıca.
    order = [k for k, _ in MATCH_COLUMNS]
    for g in groups.values():
        chips = []
        for it in g["items"]:
            for plat in (it["platforms"] or [None]):
                chips.append({"platform": plat, "name": it["name"], "id": it["id"]})
        seen_chip, uniq = set(), []
        for c in chips:  # aynı platformda aynı ad bir kez görünsün
            k = (c["platform"], _norm_product(c["name"]))
            if c["platform"] and k in seen_chip:
                continue
            seen_chip.add(k)
            uniq.append(c)
        chips = uniq
        chips.sort(key=lambda c: (order.index(c["platform"]) if c["platform"] in order else 99, c["name"].casefold()))
        g["chips"] = chips
        g["same_multi"] = sum(1 for c in chips if c["id"] is None) > 1
        have = {c["platform"] for c in chips if c["platform"]}
        g["count"] = len(have)
        # Yemeksepeti listesi sipariş geçmişinden geldiği için eksik sayılmaz.
        g["missing"] = [k for k in order if k != "yemeksepeti" and k not in have and catalog.get(k)]
    # Öneriler: henüz bağlanmamış ürünlerden farklı platformlarda olup adı aynı/çok benzer olanlar.
    canon_keys = {_norm_product(a.canonical_name) for a in aliases}
    alias_keys = {a.alias_key for a in aliases}
    free = {}
    for plat, items in catalog.items():
        for it in items:
            k = _norm_product(it["name"])
            if k in alias_keys or k in canon_keys:
                continue
            free.setdefault(it["name"], set()).add(plat)
    suggestions = []
    for names in alias_suggestions(list(free), loose_volume=True):
        plats = set().union(*(free[n] for n in names))
        # Adları yalnız büyük/küçük harfle ayrışanlar zaten aynı ürün sayılıyor; öneriye gerek yok.
        if len(plats) < 2 or len({_norm_product(n) for n in names}) < 2:
            continue
        chips = sorted(({"name": n, "platform": p} for n in names for p in free[n]),
                       key=lambda c: (order.index(c["platform"]), c["name"].casefold()))
        # Önerilen ad: en çok platformda geçen, eşitse en kısa ad (hacim yazısı olmadan)
        best = sorted(names, key=lambda n: (-len(free[n]), bool(re.search(r"\d+\s*ml", n, re.I)), len(n)))[0]
        suggestions.append({"names": names, "chips": chips, "canonical": best, "count": len(plats)})
    suggestions.sort(key=lambda g: (-g["count"], g["canonical"].casefold()))
    linked = {a.alias_key: a.canonical_name for a in aliases}
    return render_template("dashboard/platform_matching.html", suggestions=suggestions[:40], columns=MATCH_COLUMNS, catalog=catalog,
                           notes=notes, groups=sorted(groups.values(), key=lambda g: g["name"].casefold()),
                           linked=linked, canon={k: g["name"] for k, g in groups.items()},
                           norm=_norm_product)
