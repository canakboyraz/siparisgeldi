"""Açılış / kapanış: baristanın ekranı (/s/<token>/vardiya) ve panel (/panel/acilis-kapanis)."""
from datetime import date

from flask import (Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, url_for)
from flask_login import current_user, login_required

import shift
import stock
from extensions import db
from models import ShiftCheck, ShiftDay
from routes.stock import _owner, _pin_ok, _setting_or_404

shift_public_bp = Blueprint("shift_public", __name__)
shift_bp = Blueprint("shift", __name__)

GUNLER = ("Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar")
SLUG = {"acilis": "open", "kapanis": "close"}


def _day_text(day):
    return f"{day.strftime('%d.%m.%Y')} {GUNLER[day.weekday()]}"


# ── Barista ekranı ──────────────────────────────────────────────────────────

@shift_public_bp.get("/s/<token>/vardiya")
@shift_public_bp.get("/s/<token>/vardiya/<slug>")
def page(token, slug=None):
    setting = _setting_or_404(token)
    owner = _owner(setting)
    if slug is not None and slug not in SLUG:
        abort(404)
    if not _pin_ok(setting):
        return render_template("stock/pin.html", setting=setting, owner=owner, nxt="vardiya")
    kind = SLUG[slug] if slug else shift.default_shift()
    day = shift.business_day()
    row = shift.get_day(owner.id, day, kind)
    names = [n for (n,) in db.session.query(ShiftDay.signed_by).filter(
        ShiftDay.user_id == owner.id, ShiftDay.signed_by.isnot(None)).distinct().limit(12)]
    return render_template("shift/page.html", setting=setting, owner=owner, kind=kind, day=day, day_text=_day_text(day),
                           groups=shift.sections(shift.tasks(owner.id, kind)), checks=shift.checks(row), row=row,
                           cash=shift.cash_counts(row), notes=shift.NOTES, title=shift.SHIFTS[kind], names=names)


@shift_public_bp.post("/s/<token>/vardiya/<slug>/<action>")
def save(token, slug, action):
    setting = _setting_or_404(token)
    if slug not in SLUG or action not in ("tik", "kasa", "tamamla"):
        abort(404)
    if not _pin_ok(setting):
        return jsonify({"ok": False, "message": "PIN süresi doldu; sayfayı yenile."}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "message": "Kaydedilemedi."}), 400
    day, kind, uid = shift.business_day(), SLUG[slug], setting.user_id
    if data.get("day") != day.isoformat():       # sayfa dünden açık kalmış
        return jsonify({"ok": False, "reload": True, "message": "Yeni gün başladı. Sayfa yenileniyor."}), 409
    who = stock.clean(str(data.get("who") or ""), 60)
    if len(who) < 2:
        return jsonify({"ok": False, "message": "Önce adını yaz."}), 400
    try:
        if action == "tik":
            shift.set_check(uid, day, kind, int(data.get("task") or 0), bool(data.get("done")), who)
            out = {}
        elif action == "kasa":
            counts = data.get("counts")
            out = {"total": shift.save_cash(uid, day, kind, counts if isinstance(counts, dict) else {}, who).cash_total}
        else:
            row = shift.sign(uid, day, kind, who, str(data.get("note") or ""))
            out = {"by": row.signed_by, "at": current_app.jinja_env.filters["yerel"](row.signed_at).strftime("%H:%M")}
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "message": str(exc)}), 400
    response = jsonify({"ok": True, **out})
    response.set_cookie("sg_sayim_ad", who, max_age=180 * 24 * 3600, samesite="Lax",
                        secure=bool(current_app.config.get("SESSION_COOKIE_SECURE")))
    return response


# ── Panel ───────────────────────────────────────────────────────────────────

@shift_bp.get("")
@login_required
def index():
    setting = stock.get_setting(current_user, create=True)
    day = shift.business_day()
    today = {k: shift.summary(shift.get_day(current_user.id, day, k), current_user.id, k) for k in shift.SHIFTS}
    return render_template("shift/index.html", has_tasks=shift.has_tasks(current_user), today=today, day=day,
                           shifts=shift.SHIFTS, rows=shift.history(current_user.id), tl=shift.tl, day_text=_day_text,
                           link=url_for("shift_public.page", token=setting.token, _external=True))


@shift_bp.get("/<gun>")
@login_required
def detail(gun):
    try:
        day = date.fromisoformat(gun)
    except ValueError:
        abort(404)
    parts = []
    for kind, title in shift.SHIFTS.items():
        row = shift.get_day(current_user.id, day, kind)
        done = shift.checks(row)
        listed = [(t.section, t.name, done.pop(t.id, None)) for t in shift.tasks(current_user.id, kind)]
        listed += [(c.section, c.name, c) for c in done.values()]       # sonradan listeden kaldırılan işler
        parts.append((title, row, listed, shift.cash_counts(row)))
    return render_template("shift/detail.html", day=day, day_text=_day_text(day), parts=parts, tl=shift.tl,
                           notes=shift.NOTES, prev=shift.previous_close(current_user.id, day))


@shift_bp.route("/liste", methods=["GET", "POST"])
@login_required
def edit():
    if request.method == "POST":
        try:
            counts = [shift.save_list(current_user.id, k, request.form.get(k)) for k in shift.SHIFTS]
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
            return render_template("shift/edit.html", shifts=shift.SHIFTS, texts=request.form), 400
        flash(f"Kaydedildi: açılışta {counts[0]}, kapanışta {counts[1]} iş var.", "success")
        return redirect(url_for("shift.index"))
    if shift.has_tasks(current_user):
        texts = {k: shift.list_text(current_user.id, k) for k in shift.SHIFTS}
    else:
        texts = shift.DEFAULT_LISTS
    return render_template("shift/edit.html", shifts=shift.SHIFTS, texts=texts)


@shift_bp.post("/<gun>/sil")
@login_required
def delete_day(gun):
    try:
        day = date.fromisoformat(gun)
    except ValueError:
        abort(404)
    for row in ShiftDay.query.filter_by(user_id=current_user.id, day=day).all():
        ShiftCheck.query.filter_by(day_id=row.id).delete()
        db.session.delete(row)
    db.session.commit()
    flash(f"{_day_text(day)} kaydı silindi.", "success")
    return redirect(url_for("shift.index"))
