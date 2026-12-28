"""Günün fiyatları ekranı (Trendyol Go Market)."""
import requests
from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required

import daily_prices as dp

prices_bp = Blueprint("prices", __name__)


def _page(rows, **kw):
    groups = {}
    for p in rows:
        groups.setdefault(p["category"], []).append(p)
    return render_template("dashboard/daily_prices.html", groups=groups, count=len(rows), **{
        "sample": False, "missing": [], "typed": {}, "errors": {}, "review": None, "batch": "", "risky_percent": int(dp.RISKY_CHANGE * 100), **kw})


@prices_bp.route("/", methods=["GET", "POST"], strict_slashes=False)
@login_required
def index():
    intg = dp.integration(current_user.id)
    sample, missing = not intg and request.values.get("ornek") == "1", []
    if not intg and not sample:
        return render_template("dashboard/daily_prices_start.html", state="connect")
    if not sample:
        if not dp.ready(intg):
            return render_template("dashboard/daily_prices_start.html", state="store")
        if not dp.chosen(current_user.id):
            return redirect(url_for("prices.choose"))
        try:
            rows, missing = dp.products(current_user.id, intg)
        except requests.RequestException as exc:
            current_app.logger.warning("Market ürünleri alınamadı user_id=%s: %s", current_user.id, exc)
            return render_template("dashboard/daily_prices_start.html", state="error", message=dp.error_text(exc))
    else:
        rows = dp.sample_products(session.get("ornek_urunler"))
    if request.method == "GET":
        return _page(rows, sample=sample, missing=missing, batch=request.args.get("islem", "")[:120])

    changes, errors, typed = dp.read_changes(rows, request.form.getlist("barcode"), request.form.getlist("price"))
    if errors:
        flash("Bazı fiyatlar okunamadı, hiçbiri gönderilmedi. Kırmızı olanları düzelt.", "danger")
        return _page(rows, sample=sample, typed=typed, errors=errors)
    if not changes:
        flash("Değişen fiyat yok.", "info")
        return redirect(url_for("prices.index", ornek=1 if sample else None))
    if any(c["risky"] for c in changes) and request.form.get("onay") != "1":
        return _page(rows, sample=sample, typed=typed, review=changes)
    if sample:
        flash(f"Örnek ekran: gerçek hesapta {len(changes)} fiyat Trendyol'a gönderilirdi.", "success")
        return redirect(url_for("prices.index", ornek=1))
    try:
        batch = dp.send(current_user.id, intg, changes)
    except requests.RequestException as exc:
        current_app.logger.warning("Market fiyatı gönderilemedi user_id=%s: %s", current_user.id, exc)
        flash("Fiyatlar gönderilemedi. " + dp.error_text(exc), "danger")
        return _page(rows, typed=typed)
    return redirect(url_for("prices.index", islem=batch or None))


@prices_bp.route("/urunler", methods=["GET", "POST"])
@login_required
def choose():
    """Kendi ürünlerinden günlük fiyat listesine girecekleri seçme."""
    intg = dp.integration(current_user.id)
    sample = not intg and request.values.get("ornek") == "1"
    if not sample and not dp.ready(intg):
        return redirect(url_for("prices.index"))
    if request.method == "POST":
        items = dp.parse_choice(request.form.get("items"))
        if items and sample:
            session["ornek_urunler"] = [i["barcode"] for i in items][:len(dp.SAMPLE)]
        elif items:
            dp.save_choice(current_user.id, items)
        if items:
            return redirect(url_for("prices.index", ornek=1 if sample else None))
        flash("Listede en az bir ürün olmalı.", "warning")
    picked = session.get("ornek_urunler", dp.SAMPLE_CHOSEN) if sample else [i.barcode for i in dp.chosen(current_user.id)]
    return render_template("dashboard/daily_prices_choose.html", picked=picked, limit=dp.MAX_ITEMS, sample=sample)


@prices_bp.route("/tara")
@login_required
def scan():
    intg = dp.integration(current_user.id)
    if not intg and request.args.get("ornek") == "1":
        return jsonify(dp.scan_sample())
    if not dp.ready(intg):
        return jsonify(error="Market bağlantısı eksik."), 400
    try:
        return jsonify(dp.scan_page(intg, max(0, request.args.get("page", 0, type=int))))
    except requests.RequestException as exc:
        return jsonify(error=dp.error_text(exc)), 502


@prices_bp.route("/satis", methods=["POST"])
@login_required
def sale():
    intg = dp.integration(current_user.id)
    barcode = (request.form.get("barcode") or "").strip()
    if not dp.ready(intg) or not barcode or request.form.get("on") not in ("0", "1"):
        return jsonify(error="İşlem anlaşılamadı. Sayfayı yenileyip tekrar dene."), 400
    try:
        batch = dp.set_sale(current_user.id, intg, barcode, (request.form.get("title") or barcode).strip(),
                            request.form["on"] == "1")
    except requests.RequestException as exc:
        return jsonify(error=dp.error_text(exc)), 502
    return jsonify(batch=batch)


@prices_bp.route("/sonuc")
@login_required
def result():
    intg = dp.integration(current_user.id)
    if not dp.ready(intg):
        return jsonify(error="Market bağlantısı eksik."), 400
    try:
        data = dp.check_batch(current_user.id, intg, request.args.get("islem", ""))
    except requests.RequestException as exc:
        return jsonify(error=dp.error_text(exc)), 502
    return jsonify(data) if data else (jsonify(error="İşlem bulunamadı."), 404)
