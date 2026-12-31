"""Damga kartı: müşterinin QR/NFC ile açtığı sayfalar ve işletme paneli."""
from datetime import datetime

from flask import (Blueprint, abort, current_app, flash, jsonify, make_response, redirect,
                   render_template, request, url_for)
from flask_login import current_user, login_required
from itsdangerous import BadSignature, URLSafeSerializer

import loyalty
from extensions import db
from models import LoyaltyCustomer, LoyaltyProgram, LoyaltyRequest

loyalty_public_bp = Blueprint("loyalty_public", __name__)
loyalty_bp = Blueprint("loyalty", __name__)


# ── Müşteri tarafı ───────────────────────────────────────────────────────────

def _serializer():
    return URLSafeSerializer(current_app.config["SECRET_KEY"], salt="loyalty-card")


def _active_program(token):
    program = LoyaltyProgram.query.filter_by(token=token).first()
    if not program:
        abort(404)
    return program


def _customer_from_key(program, raw):
    """İmzalı kart anahtarından (çerez ya da kişiye özel link) müşteriyi bulur."""
    if not raw:
        return None
    try:
        data = _serializer().loads(raw)
    except BadSignature:
        return None
    if not isinstance(data, dict) or data.get("p") != program.id:
        return None
    return loyalty.find_customer(program, data.get("c"))


def _cookie_customer(program):
    return _customer_from_key(program, request.cookies.get(f"{loyalty.COOKIE_PREFIX}{program.id}"))


def card_key(program, customer) -> str:
    return _serializer().dumps({"p": program.id, "c": customer.id})


def _card_url(program, customer):
    return url_for("loyalty_public.my_card", token=program.token, key=card_key(program, customer))


def _with_cookie(response, program, customer):
    response.set_cookie(f"{loyalty.COOKIE_PREFIX}{program.id}", card_key(program, customer),
                        max_age=loyalty.COOKIE_MAX_AGE, httponly=True, samesite="Lax",
                        secure=bool(current_app.config.get("SESSION_COOKIE_SECURE")))
    return response


@loyalty_public_bp.route("/k/<token>", methods=["GET", "POST"])
def join(token):
    """QR/NFC'nin açtığı adres. Tanınan müşteri için damga isteği oluşturur, yeni müşteriye kayıt formu gösterir."""
    program = _active_program(token)
    if not program.is_active:
        return render_template("loyalty/closed.html", program=program)
    customer = _cookie_customer(program)
    if request.method == "GET":
        if customer:
            loyalty.request_stamp(program, customer, "visit")
            return _with_cookie(redirect(_card_url(program, customer)), program, customer)
        return render_template("loyalty/join.html", program=program, form={})

    name = " ".join((request.form.get("name") or "").split())[:40]
    phone = loyalty.normalize_phone(request.form.get("phone"))
    existing = LoyaltyCustomer.query.filter_by(program_id=program.id, phone=phone).first() if phone else None
    error = None
    if not phone:
        error = "Telefon numaranı 05XX XXX XX XX şeklinde yaz."
    elif existing:
        pass  # Kayıtlı numara: ad ve onay ilk kayıtta alındı, sadece telefon yeterli.
    elif len(name) < 2:
        error = "Bu numarayla kart yok. Yeni kart için adını da yaz."
    elif request.form.get("consent") != "1":
        error = "Devam etmek için aydınlatma metnini onayla."
    if error:
        return render_template("loyalty/join.html", program=program, error=error,
                               form={"name": name, "phone": request.form.get("phone", "")}), 400
    if existing:
        # Daha önce katılmış (ör. yeni telefon): hoş geldin damgası verilmez, normal ziyaret isteği oluşur.
        customer = existing
        loyalty.request_stamp(program, customer, "visit")
    else:
        customer = LoyaltyCustomer(program_id=program.id, name=name, phone=phone)
        db.session.add(customer)
        db.session.commit()
        loyalty.request_stamp(program, customer, "welcome")
    return _with_cookie(redirect(_card_url(program, customer)), program, customer)


def _claim_serializer():
    return URLSafeSerializer(current_app.config["SECRET_KEY"], salt="loyalty-order")


def order_claim_url(program, order) -> str:
    """Paket fişine basılan tek kullanımlık damga adresi (siparişe özel, imzalı)."""
    claim = _claim_serializer().dumps({"p": program.id, "o": order.id})
    return url_for("loyalty_public.order_claim", token=program.token, claim=claim, _external=True)


def table_claim_url(program, table_order) -> str:
    """Masa siparişinin durum sayfasındaki tek kullanımlık damga adresi."""
    claim = _claim_serializer().dumps({"p": program.id, "t": table_order.id})
    return url_for("loyalty_public.order_claim", token=program.token, claim=claim, _external=True)


class TableClaim:
    """Masa siparişini damga kuralları için siparişe benzetir. Damga kaydında paket
    siparişleriyle karışmasın diye kimlik eksi işaretli tutulur."""
    is_table = True

    def __init__(self, table_order):
        self.table_order = table_order
        self.id = -table_order.id
        self.user_id = table_order.user_id
        self.created_at = table_order.created_at
        self.status = table_order.status


def _claim_order(program, claim):
    try:
        data = _claim_serializer().loads(claim)
    except BadSignature:
        return None
    if not isinstance(data, dict) or data.get("p") != program.id:
        return None
    if isinstance(data.get("t"), int):
        from models import TableOrder
        t = db.session.get(TableOrder, data["t"])
        return TableClaim(t) if t else None
    from models import Order
    return db.session.get(Order, data.get("o")) if isinstance(data.get("o"), int) else None


CLAIM_MESSAGES = {
    "used": "Bu fişin damgası başka bir kartta kullanılmış.",
}


def _finish_claim(program, customer, order):
    result = loyalty.claim_order(program, customer, order)
    if result in CLAIM_MESSAGES:
        return _with_cookie(make_response(render_template("loyalty/closed.html", program=program,
                                                           message=CLAIM_MESSAGES[result])), program, customer)
    return _with_cookie(redirect(_card_url(program, customer)), program, customer)


@loyalty_public_bp.route("/k/<token>/s/<claim>", methods=["GET", "POST"])
def order_claim(token, claim):
    """Paket fişindeki QR: kayıtlı müşteriye damgayı hemen işler, yeni müşteriyi kayıt edip işler."""
    program = _active_program(token)
    order = _claim_order(program, claim)
    problem = loyalty.order_claim_problem(program, order)
    if problem:
        return render_template("loyalty/closed.html", program=program, message=problem), 410
    customer = _cookie_customer(program)
    if request.method == "GET":
        if customer:
            return _finish_claim(program, customer, order)
        return render_template("loyalty/join.html", program=program, form={}, order_claim=True)

    name = " ".join((request.form.get("name") or "").split())[:40]
    phone = loyalty.normalize_phone(request.form.get("phone"))
    existing = LoyaltyCustomer.query.filter_by(program_id=program.id, phone=phone).first() if phone else None
    error = None
    if not phone:
        error = "Telefon numaranı 05XX XXX XX XX şeklinde yaz."
    elif existing:
        pass
    elif len(name) < 2:
        error = "Bu numarayla kart yok. Yeni kart için adını da yaz."
    elif request.form.get("consent") != "1":
        error = "Devam etmek için aydınlatma metnini onayla."
    if error:
        return render_template("loyalty/join.html", program=program, error=error, order_claim=True,
                               form={"name": name, "phone": request.form.get("phone", "")}), 400
    customer = existing
    if not customer:
        customer = LoyaltyCustomer(program_id=program.id, name=name, phone=phone)
        db.session.add(customer)
        db.session.commit()
        loyalty.request_stamp(program, customer, "welcome")
    return _finish_claim(program, customer, order)


def _render_card(program, customer):
    key = card_key(program, customer)
    import wallet
    response = make_response(render_template(
        "loyalty/card.html", program=program, customer=customer, card_key=key,
        wallet_ready=wallet.is_configured(),
        card_url=url_for("loyalty_public.my_card", token=program.token, key=key, _external=True),
        state=loyalty.card_state(program, customer)))
    response.headers["Cache-Control"] = "no-store"   # damga/ödül her açılışta güncel görünsün
    return response


@loyalty_public_bp.route("/k/<token>/kart")
def card(token):
    program = _active_program(token)
    customer = _cookie_customer(program)
    if not customer:
        return redirect(url_for("loyalty_public.join", token=token))
    return _render_card(program, customer)


@loyalty_public_bp.route("/k/<token>/kartim/<key>")
def my_card(token, key):
    """Kişiye özel kart linki: sadece kartı gösterir, damga isteği oluşturmaz (ana ekrana eklenen adres)."""
    program = _active_program(token)
    customer = _customer_from_key(program, key)
    if not customer:
        return redirect(url_for("loyalty_public.join", token=token))
    return _with_cookie(make_response(_render_card(program, customer)), program, customer)


@loyalty_public_bp.route("/k/<token>/kartim/<key>/manifest.webmanifest")
def card_manifest(token, key):
    program = _active_program(token)
    customer = _customer_from_key(program, key)
    if not customer:
        abort(404)
    start = url_for("loyalty_public.my_card", token=token, key=key)
    icons = [{"src": url_for("loyalty_public.app_icon", size=px), "sizes": f"{px}x{px}", "type": "image/png",
              "purpose": "any maskable"} for px in (192, 512)]
    response = jsonify({"name": f"{program.name} damga kartım", "short_name": program.name[:12],
                        "id": start, "start_url": start, "scope": "/k/", "display": "standalone",
                        "background_color": "#153028", "theme_color": "#153028", "icons": icons})
    response.mimetype = "application/manifest+json"
    return response


@loyalty_public_bp.route("/k/ikon-<int:size>.png")
def app_icon(size):
    """Ana ekran / uygulama simgesi (damga işareti)."""
    import wallet
    if size not in (180, 192, 512):
        abort(404)
    response = make_response(wallet.app_icon_png(size))
    response.mimetype = "image/png"
    response.headers["Cache-Control"] = "public, max-age=604800"
    return response


SERVICE_WORKER_JS = """// SiparişGeldi damga kartı: ana ekrana eklenebilir uygulama + çevrimdışı son görünüm
const CACHE = "sg-kart-v1";
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET" || req.mode !== "navigate") return;
  e.respondWith(fetch(req).then((res) => {
    const copy = res.clone();
    caches.open(CACHE).then((c) => c.put(req, copy)).catch(() => {});
    return res;
  }).catch(() => caches.match(req)));
});
"""


@loyalty_public_bp.route("/k/sw.js")
def service_worker():
    response = make_response(SERVICE_WORKER_JS)
    response.mimetype = "application/javascript"
    response.headers["Cache-Control"] = "no-cache"
    return response


@loyalty_public_bp.route("/k/<token>/kartim/<key>/cuzdan.pkpass")
def wallet_pass(token, key):
    """Apple Cüzdan'a ekle: müşteriye özel imzalı .pkpass."""
    import wallet
    from routes.wallet import pkpass_response
    program = _active_program(token)
    customer = _customer_from_key(program, key)
    if not customer or not wallet.is_configured():
        abort(404)
    try:
        return pkpass_response(program, customer)
    except Exception:  # noqa: BLE001
        current_app.logger.exception("[WALLET] .pkpass üretilemedi")
        return render_template("loyalty/closed.html", program=program,
                               message="Cüzdan kartı şu an hazırlanamadı. Kartın bu sayfada geçerli."), 503


@loyalty_public_bp.route("/k/<token>/durum")
def status(token):
    program = _active_program(token)
    customer = _customer_from_key(program, request.args.get("a")) or _cookie_customer(program)
    if not customer:
        return jsonify({"error": "unknown"}), 404
    response = jsonify(loyalty.card_state(program, customer))
    response.headers["Cache-Control"] = "no-store"
    return response


@loyalty_public_bp.post("/k/<token>/cikis")
def forget(token):
    program = _active_program(token)
    response = make_response(redirect(url_for("loyalty_public.join", token=token)))
    response.delete_cookie(f"{loyalty.COOKIE_PREFIX}{program.id}")
    return response


# ── Oyun: "Tam Kıvamında" ────────────────────────────────────────────────────

def _played_on_device(program) -> bool:
    """Aynı telefonda başka numarayla ikinci hak alınmasın."""
    import loyalty_game
    return request.cookies.get(f"sg_oyun_{program.id}") == loyalty_game._today()


def _game_customer(program):
    return _customer_from_key(program, request.args.get("a")) or _cookie_customer(program)


@loyalty_public_bp.context_processor
def _game_context():
    import loyalty_game
    return {"game_open": loyalty_game.is_open}


@loyalty_public_bp.get("/k/<token>/oyun/deneme")
def game_practice(token):
    """Deneme bardakları: hak, damga ve sayaç etkilenmez."""
    import loyalty_game
    program = _active_program(token)
    if not (program.is_active and loyalty_game.settings(program).enabled):
        abort(404)
    response = jsonify({"rounds": loyalty_game.practice_rounds(loyalty_game.settings(program).difficulty)})
    response.headers["Cache-Control"] = "no-store"
    return response


@loyalty_public_bp.route("/k/<token>/oyun")
def game(token):
    import loyalty_game
    program = _active_program(token)
    customer = _game_customer(program)
    if not customer:
        return redirect(url_for("loyalty_public.join", token=token))
    state = loyalty_game.state(program, customer)
    if not program.is_active or state == "off":
        return redirect(_card_url(program, customer))
    if state == "ready" and _played_on_device(program):
        state = "played"
    key = card_key(program, customer)
    response = make_response(render_template(
        "loyalty/game.html", program=program, trial=False, state=state, game=loyalty_game.settings(program),
        cups=loyalty_game.CUPS, lives=loyalty_game.LIVES, card_url=_card_url(program, customer), practice=loyalty_game.practice_plan(),
        practice_url=url_for("loyalty_public.game_practice", token=token),
        start_url=url_for("loyalty_public.game_start", token=token, a=key),
        finish_url=url_for("loyalty_public.game_finish", token=token, a=key)))
    response.headers["Cache-Control"] = "no-store"
    return response


@loyalty_public_bp.post("/k/<token>/oyun/basla")
def game_start(token):
    import loyalty_game
    program = _active_program(token)
    customer = _game_customer(program) or abort(404)
    play = loyalty_game.start(program, customer) if program.is_active and not _played_on_device(program) else None
    if not play:
        return jsonify({"error": "Bugünkü hakkın bitmiş ya da oyun şu an kapalı."}), 409
    response = jsonify({"rounds": loyalty_game.plan(play.seed, play.difficulty)})
    response.set_cookie(f"sg_oyun_{program.id}", play.day, max_age=86400, httponly=True, samesite="Lax",
                        secure=bool(current_app.config.get("SESSION_COOKIE_SECURE")))
    return response


@loyalty_public_bp.post("/k/<token>/oyun/bitir")
def game_finish(token):
    import loyalty_game
    program = _active_program(token)
    customer = _game_customer(program) or abort(404)
    data = request.get_json(silent=True)
    play = loyalty_game.finish(program, customer, data.get("holds") if isinstance(data, dict) else None)
    if not play:
        return jsonify({"error": "Oyun bulunamadı."}), 404
    return jsonify({"won": play.result == "won", "cups": play.cups, "stamps": play.stamps})


# ── İşletme paneli ───────────────────────────────────────────────────────────

def _int(name, default, low, high):
    try:
        return max(low, min(high, int(request.form.get(name, default))))
    except (TypeError, ValueError):
        return default


@loyalty_bp.route("", methods=["GET", "POST"])
@login_required
def setup():
    program = loyalty.get_program(current_user)
    if request.method == "POST":
        if not program:
            program = LoyaltyProgram(user_id=current_user.id, token=loyalty.new_token(), name=current_user.name[:80])
            db.session.add(program)
        program.name = " ".join((request.form.get("name") or program.name).split())[:80] or current_user.name[:80]
        program.reward = " ".join((request.form.get("reward") or program.reward or "").split())[:80] or "1 kahve bedava"
        program.stamps_required = _int("stamps_required", 6, 2, 30)
        program.welcome_stamps = _int("welcome_stamps", 2, 1, 10)
        program.stamps_per_visit = _int("stamps_per_visit", 1, 1, 5)
        program.cooldown_minutes = _int("cooldown_minutes", 30, 0, 24 * 60)
        program.is_active = request.form.get("is_active", "1") == "1"
        program.order_stamps_enabled = request.form.get("order_stamps_enabled") == "1"
        program.order_claim_days = _int("order_claim_days", 3, 1, 14)
        db.session.commit()
        flash("Damga kartı ayarları kaydedildi.", "success")
        return redirect(url_for("loyalty.setup"))

    customers, pending, stats = [], [], {}
    q = (request.args.get("q") or "").strip()
    only_wallet = request.args.get("cuzdan") == "1"
    wallet_ids = set()
    if program:
        query = LoyaltyCustomer.query.filter_by(program_id=program.id)
        if q:
            digits = "".join(ch for ch in q if ch.isdigit())
            like = f"%{q}%"
            query = query.filter(db.or_(LoyaltyCustomer.name.ilike(like),
                                        LoyaltyCustomer.phone.like(f"%{digits}%") if digits else db.false()))
        from models import WalletRegistration
        wallet_q = (db.session.query(WalletRegistration.customer_id).join(
            LoyaltyCustomer, LoyaltyCustomer.id == WalletRegistration.customer_id)
            .filter(LoyaltyCustomer.program_id == program.id).distinct())
        wallet_ids = {row[0] for row in wallet_q.all()}
        if only_wallet:
            query = query.filter(LoyaltyCustomer.id.in_(wallet_ids or {0}))
        customers = query.order_by(LoyaltyCustomer.last_visit_at.desc().nullslast(), LoyaltyCustomer.id.desc()).limit(100).all()
        pending = (LoyaltyRequest.query.filter_by(program_id=program.id, status="pending")
                   .order_by(LoyaltyRequest.id.asc()).all())
        base = LoyaltyCustomer.query.filter_by(program_id=program.id)
        stats = {
            "customers": base.count(),
            "stamps": db.session.query(db.func.coalesce(db.func.sum(LoyaltyCustomer.lifetime_stamps), 0))
                      .filter(LoyaltyCustomer.program_id == program.id).scalar(),
            "rewards": db.session.query(db.func.coalesce(db.func.sum(LoyaltyCustomer.rewards_redeemed), 0))
                       .filter(LoyaltyCustomer.program_id == program.id).scalar(),
            "ready": base.filter(LoyaltyCustomer.stamps >= program.stamps_required).count(),
        }
    import wallet
    import loyalty_game
    import loyalty_notify
    import wallet_theme
    card_look = wallet.card_style(program.id) if program else None
    wallet_info = {}
    if program:
        holders = loyalty_notify.wallet_customers(program)
        wallet_info = {
            "ready": wallet.is_configured(),
            "holders": holders.count(),
            "due": len(loyalty_notify.due_reminders(program)),
            "last": holders.filter(LoyaltyCustomer.wallet_message_at.isnot(None))
                    .order_by(LoyaltyCustomer.wallet_message_at.desc()).first(),
        }
    return render_template("loyalty/setup.html", program=program, customers=customers, pending=pending,
                           stats=stats, q=q, mask_phone=loyalty.mask_phone, wallet_info=wallet_info,
                           wallet_ids=wallet_ids, only_wallet=only_wallet,
                           themes={k: wallet_theme.THEMES[k] for k in wallet_theme.CHOICES},
                           theme="klasik" if wallet.active_theme(card_look) == "klasik" else "yilbasi",
                           has_card_logo=bool(card_look and card_look.logo),
                           game=loyalty_game.settings(program) if program else None, game_levels=loyalty_game.LEVELS,
                           game_stats=loyalty_game.week_stats(program) if program else {},
                           join_url=url_for("loyalty_public.join", token=program.token, _external=True) if program else "")


@loyalty_bp.post("/kart-tasarimi")
@login_required
def card_design():
    """Apple Cüzdan kartının teması ve logosu; kartı ekleyenlerin telefonunda da yenilenir."""
    import loyalty_notify
    import wallet
    import wallet_theme
    from models import LoyaltyCardStyle
    program = loyalty.get_program(current_user) or abort(404)
    style = wallet.card_style(program.id) or LoyaltyCardStyle(program_id=program.id)
    upload = request.files.get("logo")
    if upload and upload.filename:
        try:
            style.logo = wallet_theme.logo_from_upload(upload.stream)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("loyalty.setup") + "#kart-tasarimi")
    elif request.form.get("logo_remove") == "1":
        style.logo = None
    style.theme, style.until = wallet_theme.pick(request.form.get("theme"))
    style.changed_at = datetime.utcnow()
    db.session.add(style)
    db.session.commit()
    ids = [c.id for c in loyalty_notify.wallet_customers(program)]
    wallet.push_customers(current_app._get_current_object(), ids)
    flash(f"Kart tasarımı kaydedildi. {len(ids)} Cüzdan kartı birkaç dakika içinde yenilenir.", "success")
    return redirect(url_for("loyalty.setup") + "#kart-tasarimi")


@loyalty_bp.get("/kart-tasarimi/<theme>.png")
@login_required
def card_design_preview(theme):
    import wallet
    import wallet_theme
    program = loyalty.get_program(current_user) or abort(404)
    if theme not in wallet_theme.THEMES:
        abort(404)
    required, shown = program.stamps_required, (program.stamps_required + 1) // 2
    body = (wallet.strip_png(required, shown, 750, 246) if theme == "klasik"
            else wallet_theme.strip_png(theme, required, shown, 750, 246))
    response = make_response(body)
    response.headers["Content-Type"] = "image/png"
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


@loyalty_bp.post("/oyun")
@login_required
def game_settings():
    import loyalty_game
    program = loyalty.get_program(current_user) or abort(404)
    loyalty_game.save(program, request.form.get("enabled") == "1", _int("difficulty", 2, 1, 3), _int("weekly_limit", 3, 1, 50))
    flash("Oyun ayarları kaydedildi.", "success")
    return redirect(url_for("loyalty.setup") + "#oyun")


@loyalty_bp.route("/oyun/dene")
@login_required
def game_trial():
    """İşletme sahibi zorluğu kendi dener; hak, damga ve sayaç etkilenmez."""
    import secrets
    import loyalty_game
    program = loyalty.get_program(current_user) or abort(404)
    level = request.args.get("zorluk", loyalty_game.settings(program).difficulty, type=int)
    level = level if level in loyalty_game.LEVELS else 2
    if request.args.get("yeni") or request.args.get("ogren"):
        rounds = loyalty_game.practice_rounds(level) if request.args.get("ogren") else loyalty_game.plan(secrets.token_hex(8), level)
        response = jsonify({"rounds": rounds})
        response.headers["Cache-Control"] = "no-store"
        return response
    return render_template("loyalty/game.html", program=program, trial=True, state="ready", level=level,
                           levels=loyalty_game.LEVELS, game=loyalty_game.settings(program), cups=loyalty_game.CUPS, lives=loyalty_game.LIVES,
                           card_url=url_for("loyalty.setup") + "#oyun", practice=loyalty_game.practice_plan(),
                           practice_url=url_for("loyalty.game_trial", zorluk=level, ogren=1),
                           start_url=url_for("loyalty.game_trial", zorluk=level, yeni=1), finish_url="")


@loyalty_bp.post("/bildirim")
@login_required
def notify_settings():
    program = loyalty.get_program(current_user) or abort(404)
    program.notify_enabled = request.form.get("notify_enabled") == "1"
    program.notify_inactive_days = _int("notify_inactive_days", 7, 1, 90)
    program.notify_min_hours = 24 if request.form.get("notify_min_hours") not in ("72", "168") else int(request.form["notify_min_hours"])
    program.notify_max_reminders = _int("notify_max_reminders", 3, 1, 30)
    db.session.commit()
    flash("Bildirim ayarları kaydedildi.", "success")
    return redirect(url_for("loyalty.setup") + "#bildirimler")


@loyalty_bp.post("/duyuru")
@login_required
def announce():
    import loyalty_notify
    program = loyalty.get_program(current_user) or abort(404)
    text = " ".join((request.form.get("message") or "").split())[:140]
    if len(text) < 5:
        flash("Duyuru metni en az 5 karakter olmalı.", "danger")
        return redirect(url_for("loyalty.setup") + "#bildirimler")
    sent, skipped = loyalty_notify.broadcast(program, text)
    if sent:
        msg = f"Duyuru {sent} kişinin Cüzdan kartına gönderildi."
        if skipped:
            msg += f" {skipped} kişi son bildirimini yakın zamanda aldığı için atlandı."
        flash(msg, "success")
    else:
        flash("Duyuru gönderilmedi: Cüzdan'da kartı olan ya da sıklık sınırına uyan müşteri yok.", "danger")
    return redirect(url_for("loyalty.setup") + "#bildirimler")


def _request_json(req, program):
    customer = req.customer
    return {
        "id": req.id, "code": req.code, "kind": req.kind, "stamps": req.stamps,
        "name": customer.name, "phone": loyalty.mask_phone(customer.phone),
        "current": customer.stamps, "required": program.stamps_required,
        "reward_ready": customer.stamps >= program.stamps_required, "reward": program.reward,
        "customer_id": customer.id,
        "age_seconds": int((datetime.utcnow() - req.created_at).total_seconds()) if req.created_at else 0,
    }


@loyalty_bp.route("/bekleyen")
@login_required
def pending_json():
    program = loyalty.get_program(current_user)
    if not program:
        return jsonify({"items": []})
    items = (LoyaltyRequest.query.filter_by(program_id=program.id, status="pending")
             .order_by(LoyaltyRequest.id.asc()).limit(10).all())
    response = jsonify({"items": [_request_json(r, program) for r in items]})
    response.headers["Cache-Control"] = "no-store"
    return response


def _next_url():
    target = request.form.get("next") or ""
    return target if target.startswith("/") and not target.startswith("//") else url_for("loyalty.setup")


def _wants_json():
    return request.headers.get("X-Requested-With") == "fetch" or request.accept_mimetypes.best == "application/json"


@loyalty_bp.post("/istek/<int:req_id>/<action>")
@login_required
def decide(req_id, action):
    program = loyalty.get_program(current_user)
    req = LoyaltyRequest.query.filter_by(id=req_id, program_id=program.id).first_or_404() if program else abort(404)
    ok = loyalty.approve(req) if action == "onay" else loyalty.reject(req) if action == "red" else abort(404)
    if _wants_json():
        return jsonify({"ok": ok, "status": req.status, "current": req.customer.stamps,
                        "reward_ready": req.customer.stamps >= program.stamps_required})
    if ok:
        flash(f"{req.customer.name}: +{req.stamps} damga eklendi." if action == "onay" else "İstek reddedildi.", "success")
    else:
        flash("Bu istek zaten sonuçlanmış.", "warning")
    return redirect(_next_url())


@loyalty_bp.post("/musteri/<int:customer_id>/odul")
@login_required
def give_reward(customer_id):
    program = loyalty.get_program(current_user) or abort(404)
    customer = loyalty.find_customer(program, customer_id) or abort(404)
    ok = loyalty.redeem(program, customer)
    if _wants_json():
        return jsonify({"ok": ok, "current": customer.stamps})
    flash(f"{customer.name}: {program.reward} verildi." if ok else "Ödül için yeterli damga yok.", "success" if ok else "warning")
    return redirect(_next_url())


@loyalty_bp.post("/musteri/<int:customer_id>/sil")
@login_required
def delete_customer(customer_id):
    program = loyalty.get_program(current_user) or abort(404)
    customer = loyalty.find_customer(program, customer_id) or abort(404)
    from models import WalletRegistration
    from models import LoyaltyPlay
    WalletRegistration.query.filter_by(customer_id=customer.id).delete()
    LoyaltyPlay.query.filter_by(program_id=program.id, customer_id=customer.id).delete()
    db.session.delete(customer)
    db.session.commit()
    flash("Müşteri ve damga geçmişi silindi.", "success")
    return redirect(url_for("loyalty.setup"))


HISTORY_FILTERS = {
    "": ("Tümü", None),
    "bekleyen": ("Bekleyen", ("pending", None)),
    "onay": ("Onaylanan", ("approved", ("welcome", "visit", "order", "game"))),
    "red": ("Reddedilen", ("rejected", None)),
    "odul": ("Ödül", ("approved", ("reward",))),
}


@loyalty_bp.route("/hareketler")
@login_required
def history():
    """Tüm damga istekleri ve ödüller: bekleyen, onaylanan, reddedilen; tarih ve müşteri filtresi."""
    import pytz
    from datetime import date as _date, timedelta
    program = loyalty.get_program(current_user) or abort(404)
    tz = pytz.timezone("Europe/Istanbul")
    status_key = request.args.get("durum", "")
    status_key = status_key if status_key in HISTORY_FILTERS else ""
    q = (request.args.get("q") or "").strip()
    try:
        day_from = _date.fromisoformat(request.args.get("baslangic", ""))
    except ValueError:
        day_from = None
    try:
        day_to = _date.fromisoformat(request.args.get("bitis", ""))
    except ValueError:
        day_to = None

    def to_utc(day):
        return tz.localize(datetime.combine(day, datetime.min.time())).astimezone(pytz.utc).replace(tzinfo=None)

    base = (LoyaltyRequest.query.join(LoyaltyCustomer, LoyaltyRequest.customer_id == LoyaltyCustomer.id)
            .filter(LoyaltyRequest.program_id == program.id))
    if day_from:
        base = base.filter(LoyaltyRequest.created_at >= to_utc(day_from))
    if day_to:
        base = base.filter(LoyaltyRequest.created_at < to_utc(day_to + timedelta(days=1)))
    if q:
        digits = "".join(ch for ch in q if ch.isdigit())
        base = base.filter(db.or_(LoyaltyCustomer.name.ilike(f"%{q}%"),
                                  LoyaltyCustomer.phone.like(f"%{digits}%") if digits else db.false()))

    def apply(query, key):
        rule = HISTORY_FILTERS[key][1]
        if not rule:
            return query
        status, kinds = rule
        query = query.filter(LoyaltyRequest.status == status)
        return query.filter(LoyaltyRequest.kind.in_(kinds)) if kinds else query

    counts = {key: apply(base, key).count() for key in HISTORY_FILTERS}
    page = request.args.get("page", 1, type=int)
    rows = apply(base, status_key).order_by(LoyaltyRequest.id.desc()).paginate(page=page, per_page=30, error_out=False)
    return render_template("loyalty/history.html", program=program, rows=rows, counts=counts,
                           filters=HISTORY_FILTERS, status_key=status_key, q=q,
                           day_from=day_from.isoformat() if day_from else "",
                           day_to=day_to.isoformat() if day_to else "", mask_phone=loyalty.mask_phone)


@loyalty_bp.route("/afis")
@login_required
def poster():
    program = loyalty.get_program(current_user) or abort(404)
    return render_template("loyalty/poster.html", program=program,
                           join_url=url_for("loyalty_public.join", token=program.token, _external=True))


# ── Kasada kart okutma ───────────────────────────────────────────────────────

def _key_from_code(program, code):
    """Okutulan QR: kişiye özel kart linki (…/k/<token>/kartim/<anahtar>) ya da yalnız anahtar."""
    code = (code or "").strip()
    if "/kartim/" in code:
        head, _, key = code.partition("/kartim/")
        if not head.rstrip("/").endswith(f"/k/{program.token}"):
            return None
        return key.split("/")[0].split("?")[0]
    return code if "." in code and len(code) < 200 else None


def _scan_json(program, customer, status, req=None, left=0):
    return {
        "ok": status == "ok", "status": status, "customer_id": customer.id, "name": customer.name,
        "phone": loyalty.mask_phone(customer.phone), "added": req.stamps if req else 0,
        "current": customer.stamps, "required": program.stamps_required,
        "reward_ready": customer.stamps >= program.stamps_required, "reward": program.reward,
        "cooldown": left,
    }


@loyalty_bp.route("/okut", methods=["GET", "POST"])
@login_required
def scan():
    """Kasada müşterinin kart QR'ını (Cüzdan / ana ekran) okut ya da telefonla bul; damga anında işlenir."""
    program = loyalty.get_program(current_user)
    if request.method == "GET":
        if not program:
            return redirect(url_for("loyalty.setup"))
        return render_template("loyalty/scan.html", program=program)
    if not program:
        abort(404)
    data = request.get_json(silent=True) or request.form
    force = str(data.get("force") or "") in ("1", "true", "True")
    customer = None
    if data.get("code"):
        customer = _customer_from_key(program, _key_from_code(program, data.get("code")))
        if not customer:
            return jsonify({"ok": False, "status": "unknown",
                            "message": "Bu kod bu işletmenin damga kartı değil."}), 404
    elif data.get("phone"):
        phone = loyalty.normalize_phone(data.get("phone"))
        customer = LoyaltyCustomer.query.filter_by(program_id=program.id, phone=phone).first() if phone else None
        if not customer:
            return jsonify({"ok": False, "status": "unknown",
                            "message": "Bu numarayla kart yok. Müşteri kasadaki QR'ı okutup kayıt olabilir."}), 404
    else:
        abort(400)
    status, req, left = loyalty.stamp_now(program, customer, force=force)
    return jsonify(_scan_json(program, customer, status, req, left))
