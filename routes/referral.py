"""Tavsiye sistemi sayfaları: herkese açık davet bağlantısı ve paneldeki davet ekranı."""
from urllib.parse import quote

from flask import Blueprint, redirect, render_template, request, url_for
from flask_login import current_user, login_required

import referral

referral_bp = Blueprint("referral", __name__)


@referral_bp.route("/davet/<code>")
def invite(code):
    if current_user.is_authenticated and not getattr(current_user, "is_demo", False):
        return redirect(url_for("referral.index"))
    response = redirect(url_for("auth.register"))
    if referral.referrer_for(code):
        response.set_cookie(referral.COOKIE, referral._clean(code), max_age=referral.COOKIE_AGE,
                            httponly=True, samesite="Lax", secure=request.is_secure)
    response.headers["Cache-Control"] = "no-store"
    return response


@referral_bp.route("/panel/davet")
@login_required
def index():
    code = referral.code_for(current_user)
    link = url_for("referral.invite", code=code, _external=True) if code else None
    message = (f"Siparişleri tek ekrandan takip etmek ve gerçek kârımı görmek için SiparişGeldi kullanıyorum. "
               f"Bu bağlantıyla kayıt olup Pro'ya geçersen ikimize de {referral.REWARD_DAYS} gün hediye: {link}")
    return render_template("dashboard/referral.html", link=link, share_url="https://wa.me/?text=" + quote(message),
                           s=referral.summary(current_user), reward_days=referral.REWARD_DAYS,
                           max_rewards=referral.MAX_REWARDS_PER_YEAR)
