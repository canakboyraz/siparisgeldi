"""Uygulama fabrikası (application factory)."""
import secrets

from flask import Flask, abort, request, session
from werkzeug.middleware.proxy_fix import ProxyFix
from sqlalchemy import text

from config import Config
from extensions import db, login_manager


def _ensure_schema():
    """Mevcut veritabanlarina sonradan eklenen kolonlari guvenle ekler."""
    # Reklam gideri modeli daha sonra eklendi; eski ortamlarda tabloyu acikca
    # kontrol ederek uygulama baslangicinda hazir oldugundan emin ol.
    from models import DailyAdvertisingExpense
    DailyAdvertisingExpense.__table__.create(bind=db.engine, checkfirst=True)
    backend = db.engine.url.get_backend_name()

    if backend.startswith("postgres"):
        stmts = [
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp_number VARCHAR(30)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS notification_channel VARCHAR(20) DEFAULT 'telegram'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp_last_status VARCHAR(30)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp_last_status_at TIMESTAMP",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp_last_message_id VARCHAR(200)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp_last_error VARCHAR(300)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS order_popup_sound_enabled BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS order_popup_sound VARCHAR(20) DEFAULT 'classic'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS receipt_width VARCHAR(10) DEFAULT '80mm'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS receipt_footer VARCHAR(300)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS feature_whatsapp BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS feature_multi_platform BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_started_at TIMESTAMP",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_expires_at TIMESTAMP",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_expiry_notice_sent_on DATE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified_at TIMESTAMP",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_trial BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_demo BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS google_sub VARCHAR(64)",
            "ALTER TABLE payments ADD COLUMN IF NOT EXISTS period VARCHAR(10) DEFAULT 'monthly'",
            "ALTER TABLE adisyo_reports ADD COLUMN IF NOT EXISTS started_at TIMESTAMP",
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_google_sub ON users (google_sub)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS tgo_store_id VARCHAR(50)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS migros_group_id VARCHAR(50)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS migros_warehouse_id VARCHAR(50)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS getir_restaurant_id VARCHAR(50)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS getir_restaurant_name VARCHAR(120)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS getir_restaurant_secret_key VARCHAR(512)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS tmp_supplier_id VARCHAR(50)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS tmp_integration_ref VARCHAR(120)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS tmp_api_key VARCHAR(512)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS tmp_api_secret VARCHAR(512)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS hb_merchant_id VARCHAR(80)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS hb_username VARCHAR(120)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS hb_service_key VARCHAR(512)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS hb_environment VARCHAR(20) DEFAULT 'live'",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS hb_auto_packaging BOOLEAN DEFAULT FALSE",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS ys_chain_id VARCHAR(100)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS ys_store_id VARCHAR(100)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS ys_vendor_id VARCHAR(100)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS ys_environment VARCHAR(20) DEFAULT 'live'",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS ys_client_id VARCHAR(512)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS ys_client_secret VARCHAR(512)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS ys_mode VARCHAR(20) DEFAULT 'pos'",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS pe_restaurant_id VARCHAR(100)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS pe_api_key VARCHAR(512)",
            "CREATE INDEX IF NOT EXISTS ix_integrations_pe_restaurant_id ON integrations (pe_restaurant_id)",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS notify_weekly_report BOOLEAN DEFAULT TRUE",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS notify_monthly_report BOOLEAN DEFAULT TRUE",
            "ALTER TABLE platform_expenses ADD COLUMN IF NOT EXISTS expense_type VARCHAR(20) DEFAULT 'fixed'",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS active_hidden_at TIMESTAMP",
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_migros_store_id
            ON integrations (migros_store_id)
            WHERE platform = 'migros' AND migros_store_id IS NOT NULL
            """,
            "ALTER TABLE loyalty_programs ADD COLUMN IF NOT EXISTS notify_enabled BOOLEAN DEFAULT TRUE",
            "ALTER TABLE loyalty_programs ADD COLUMN IF NOT EXISTS notify_inactive_days INTEGER DEFAULT 7",
            "ALTER TABLE loyalty_programs ADD COLUMN IF NOT EXISTS notify_min_hours INTEGER DEFAULT 24",
            "ALTER TABLE loyalty_programs ADD COLUMN IF NOT EXISTS notify_max_reminders INTEGER DEFAULT 3",
            "ALTER TABLE loyalty_programs ADD COLUMN IF NOT EXISTS order_stamps_enabled BOOLEAN DEFAULT FALSE",
            "ALTER TABLE loyalty_programs ADD COLUMN IF NOT EXISTS order_claim_days INTEGER DEFAULT 3",
            "ALTER TABLE loyalty_customers ADD COLUMN IF NOT EXISTS wallet_message VARCHAR(200)",
            "ALTER TABLE loyalty_customers ADD COLUMN IF NOT EXISTS wallet_message_at TIMESTAMP",
            "ALTER TABLE loyalty_customers ADD COLUMN IF NOT EXISTS reminders_since_visit INTEGER DEFAULT 0",
            "ALTER TABLE menu_settings ADD COLUMN IF NOT EXISTS adisyo_send VARCHAR(10) DEFAULT 'off'",
            "ALTER TABLE menu_settings ADD COLUMN IF NOT EXISTS adisyo_tables TEXT",
            "ALTER TABLE menu_tables ADD COLUMN IF NOT EXISTS adisyo_table_id INTEGER",
            "ALTER TABLE table_orders ADD COLUMN IF NOT EXISTS adisyo_state VARCHAR(10)",
            "ALTER TABLE table_orders ADD COLUMN IF NOT EXISTS adisyo_order_id VARCHAR(40)",
            "ALTER TABLE table_orders ADD COLUMN IF NOT EXISTS adisyo_error VARCHAR(200)",
            "ALTER TABLE table_orders ADD COLUMN IF NOT EXISTS adisyo_sent_at TIMESTAMP",
            "ALTER TABLE table_orders ADD COLUMN IF NOT EXISTS paid_at TIMESTAMP",
            "ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS options TEXT",
            "ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS allergens VARCHAR(200)",
            "ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS calories INTEGER",
            "ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS info VARCHAR(200)",
            "ALTER TABLE menu_settings ADD COLUMN IF NOT EXISTS staff_tg_token VARCHAR(40)",
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_menu_settings_staff_tg_token ON menu_settings (staff_tg_token)",
            "ALTER TABLE table_order_lines ALTER COLUMN name TYPE VARCHAR(160)",
            "ALTER TABLE menu_settings ADD COLUMN IF NOT EXISTS calls_open BOOLEAN DEFAULT TRUE",
            "ALTER TABLE menu_settings ADD COLUMN IF NOT EXISTS hide_sold_out BOOLEAN DEFAULT FALSE",
            "ALTER TABLE menu_settings ADD COLUMN IF NOT EXISTS contact_phone VARCHAR(20)",
            "ALTER TABLE menu_settings ADD COLUMN IF NOT EXISTS contact_call BOOLEAN DEFAULT TRUE",
            "ALTER TABLE menu_settings ADD COLUMN IF NOT EXISTS contact_wa BOOLEAN DEFAULT TRUE",
            "ALTER TABLE menu_settings ADD COLUMN IF NOT EXISTS logo_image_id INTEGER",
            "ALTER TABLE menu_settings ADD COLUMN IF NOT EXISTS suggest_on BOOLEAN DEFAULT TRUE",
            "ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS variant_of INTEGER",
            "CREATE INDEX IF NOT EXISTS ix_menu_items_variant_of ON menu_items (variant_of)",
            "ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS size_label VARCHAR(30)",
            "ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS group_name VARCHAR(80)",
            "ALTER TABLE stock_counts ADD COLUMN IF NOT EXISTS edited_at TIMESTAMP",
            "ALTER TABLE stock_counts ADD COLUMN IF NOT EXISTS edited_by VARCHAR(60)",
        ]
    elif backend.startswith("sqlite"):
        with db.engine.begin() as conn:
            user_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(users)")).fetchall()}
            intg_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(integrations)")).fetchall()}
            stmts = []
            if "whatsapp_number" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN whatsapp_number VARCHAR(30)")
            if "notification_channel" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN notification_channel VARCHAR(20) DEFAULT 'telegram'")
            if "whatsapp_last_status" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN whatsapp_last_status VARCHAR(30)")
            if "whatsapp_last_status_at" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN whatsapp_last_status_at DATETIME")
            if "whatsapp_last_message_id" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN whatsapp_last_message_id VARCHAR(200)")
            if "whatsapp_last_error" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN whatsapp_last_error VARCHAR(300)")
            if "order_popup_sound_enabled" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN order_popup_sound_enabled BOOLEAN DEFAULT FALSE")
            if "order_popup_sound" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN order_popup_sound VARCHAR(20) DEFAULT 'classic'")
            if "receipt_width" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN receipt_width VARCHAR(10) DEFAULT '80mm'")
            if "receipt_footer" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN receipt_footer VARCHAR(300)")
            if "feature_whatsapp" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN feature_whatsapp BOOLEAN DEFAULT FALSE")
            if "feature_multi_platform" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN feature_multi_platform BOOLEAN DEFAULT FALSE")
            if "pro_started_at" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN pro_started_at DATETIME")
            if "pro_expires_at" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN pro_expires_at DATETIME")
            if "pro_expiry_notice_sent_on" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN pro_expiry_notice_sent_on DATE")
            if "email_verified_at" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN email_verified_at DATETIME")
            if "is_trial" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN is_trial BOOLEAN DEFAULT 0")
            if "is_demo" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN is_demo BOOLEAN DEFAULT 0")
            if "google_sub" not in user_cols:
                stmts.append("ALTER TABLE users ADD COLUMN google_sub VARCHAR(64)")
                stmts.append("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_google_sub ON users (google_sub)")
            if "tgo_store_id" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN tgo_store_id VARCHAR(50)")
            if "migros_group_id" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN migros_group_id VARCHAR(50)")
            if "migros_warehouse_id" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN migros_warehouse_id VARCHAR(50)")
            if "getir_restaurant_id" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN getir_restaurant_id VARCHAR(50)")
            if "getir_restaurant_name" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN getir_restaurant_name VARCHAR(120)")
            if "getir_restaurant_secret_key" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN getir_restaurant_secret_key VARCHAR(512)")
            if "tmp_supplier_id" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN tmp_supplier_id VARCHAR(50)")
            if "tmp_integration_ref" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN tmp_integration_ref VARCHAR(120)")
            if "tmp_api_key" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN tmp_api_key VARCHAR(512)")
            if "tmp_api_secret" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN tmp_api_secret VARCHAR(512)")
            if "hb_merchant_id" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN hb_merchant_id VARCHAR(80)")
            if "hb_username" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN hb_username VARCHAR(120)")
            if "hb_service_key" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN hb_service_key VARCHAR(512)")
            if "hb_environment" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN hb_environment VARCHAR(20) DEFAULT 'live'")
            if "hb_auto_packaging" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN hb_auto_packaging BOOLEAN DEFAULT FALSE")
            if "ys_chain_id" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN ys_chain_id VARCHAR(100)")
            if "ys_store_id" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN ys_store_id VARCHAR(100)")
            if "ys_vendor_id" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN ys_vendor_id VARCHAR(100)")
            if "ys_environment" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN ys_environment VARCHAR(20) DEFAULT 'live'")
            if "ys_client_id" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN ys_client_id VARCHAR(512)")
            if "ys_client_secret" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN ys_client_secret VARCHAR(512)")
            for col, ddl in (("ys_mode", "VARCHAR(20) DEFAULT 'pos'"), ("pe_restaurant_id", "VARCHAR(100)"),
                             ("pe_api_key", "VARCHAR(512)")):
                if col not in intg_cols:
                    stmts.append(f"ALTER TABLE integrations ADD COLUMN {col} {ddl}")
            if "notify_weekly_report" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN notify_weekly_report BOOLEAN DEFAULT TRUE")
            if "notify_monthly_report" not in intg_cols:
                stmts.append("ALTER TABLE integrations ADD COLUMN notify_monthly_report BOOLEAN DEFAULT TRUE")
            expense_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(platform_expenses)")).fetchall()} if conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='platform_expenses'")).fetchone() else set()
            if expense_cols and "expense_type" not in expense_cols:
                stmts.append("ALTER TABLE platform_expenses ADD COLUMN expense_type VARCHAR(20) DEFAULT 'fixed'")
            pay_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(payments)")).fetchall()} if conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='payments'")).fetchone() else set()
            if pay_cols and "period" not in pay_cols:
                stmts.append("ALTER TABLE payments ADD COLUMN period VARCHAR(10) DEFAULT 'monthly'")
            order_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(orders)")).fetchall()} if conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='orders'")).fetchone() else set()
            if order_cols and "active_hidden_at" not in order_cols:
                stmts.append("ALTER TABLE orders ADD COLUMN active_hidden_at DATETIME")
            for table, cols in (("loyalty_programs", (("notify_enabled", "BOOLEAN DEFAULT 1"),
                                                      ("notify_inactive_days", "INTEGER DEFAULT 7"),
                                                      ("notify_min_hours", "INTEGER DEFAULT 24"),
                                                      ("notify_max_reminders", "INTEGER DEFAULT 3"),
                                                      ("order_stamps_enabled", "BOOLEAN DEFAULT 0"),
                                                      ("order_claim_days", "INTEGER DEFAULT 3"))),
                                ("loyalty_customers", (("wallet_message", "VARCHAR(200)"),
                                                       ("wallet_message_at", "DATETIME"),
                                                       ("reminders_since_visit", "INTEGER DEFAULT 0")))):
                have = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()}
                stmts += [f"ALTER TABLE {table} ADD COLUMN {c} {t}" for c, t in cols if have and c not in have]
            for s in stmts:
                try:
                    conn.execute(text(s))
                except Exception as e:
                    print(f"[SCHEMA] atlandi: {s} -> {e}")
        return
    else:
        return

    _run_postgres_statements(stmts)


def _run_postgres_statements(stmts, attempts: int = 6):
    """Şema güncellemelerini tek tek, kendi işleminde çalıştırır.

    Tek işlemde yapıldığında bir hata (ör. o sırada çalışan eski sürümle kilitlenme) PostgreSQL'de
    bütün güncellemeyi sessizce geri aldırıyor, yeni kolonu bekleyen her sayfa 500 veriyordu.
    Var olan kolonlar için hiç kilit alınmaz; kilit bekleme kısa tutulup tekrar denenir."""
    import re
    import time
    from sqlalchemy.exc import OperationalError

    with db.engine.connect() as conn:
        have = {(t, c) for t, c in conn.execute(text(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()"))}
    for s in stmts:
        m = re.match(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)", s)
        if m and (m[1], m[2]) in have:
            continue
        for attempt in range(1, attempts + 1):
            try:
                with db.engine.begin() as conn:
                    conn.execute(text("SET LOCAL lock_timeout = '4s'"))
                    conn.execute(text(s))
                break
            except OperationalError as e:        # kilitlenme / kilit zaman aşımı: geçici
                if attempt == attempts:
                    if m:
                        raise                     # eksik kolonla açılmaktansa süreç yeniden başlasın
                    print(f"[SCHEMA] atlandi: {s} -> {e}")
                    break
                time.sleep(attempt)
            except Exception as e:  # noqa: BLE001
                if m:
                    raise
                print(f"[SCHEMA] atlandi: {s} -> {e}")
                break


def _pro_prices(cfg) -> dict:
    """Şablonlar için Pro fiyatları: aylık, yıllık, yıllığın aylık karşılığı ve kazanç."""
    monthly = float(cfg.get("PRO_MONTHLY_PRICE", 250) or 250)
    yearly = float(cfg.get("PRO_YEARLY_PRICE", 2500) or 2500)
    saving = max(0.0, monthly * 12 - yearly)
    return {
        "monthly": monthly,
        "yearly": yearly,
        "yearly_per_month": yearly / 12,
        "monthly_x12": monthly * 12,   # yıllık fiyatın yanında çıpa olarak gösterilir
        "per_day": monthly / 30,        # "günde yaklaşık 8 TL" çerçevesi
        "saving": saving,
        "free_months": int(round(saving / monthly)) if monthly else 0,
    }


def create_app(config_class=Config, start_scheduler=None):
    import monitoring
    monitoring.configure_logging()

    app = Flask(__name__)
    app.config.from_object(config_class)
    if not app.config.get("TESTING"):
        monitoring.init_sentry(app)

    # Reverse proxy (Railway/Render/Nginx) arkasında gerçek şema/host'u oku ki
    # url_for(_external=True) → https://siparisgeldi.net/... doğru üretilsin.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    # Eklentileri bağla
    db.init_app(app)
    login_manager.init_app(app)

    # Modeller (tablo kaydı için import şart)
    import models  # noqa: F401

    # Blueprint'ler
    from routes.public import public_bp
    from routes.auth import auth_bp
    from routes.dashboard import dashboard_bp
    from routes.webhooks import webhooks_bp
    from routes.adisyo import adisyo_bp
    from routes.admin import admin_bp
    from routes.paytr import paytr_bp
    from routes.loyalty import loyalty_bp, loyalty_public_bp

    app.register_blueprint(public_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp, url_prefix="/panel")
    app.register_blueprint(webhooks_bp, url_prefix="/webhooks")
    app.register_blueprint(adisyo_bp, url_prefix="/panel/adisyo")
    app.register_blueprint(admin_bp, url_prefix="/admin")
    app.register_blueprint(paytr_bp, url_prefix="/payment/paytr")
    from routes.referral import referral_bp
    app.register_blueprint(referral_bp)
    from routes.prices import prices_bp
    app.register_blueprint(prices_bp, url_prefix="/panel/gunluk-fiyatlar")
    app.register_blueprint(loyalty_public_bp)
    app.register_blueprint(loyalty_bp, url_prefix="/panel/sadakat")
    from routes.wallet import wallet_bp
    app.register_blueprint(wallet_bp)
    from routes.branches import branches_bp
    app.register_blueprint(branches_bp, url_prefix="/panel/subeler")
    from routes.stock import stock_bp, stock_public_bp
    app.register_blueprint(stock_public_bp)
    app.register_blueprint(stock_bp, url_prefix="/panel/sayim")
    from routes.menu import menu_bp, menu_public_bp
    app.register_blueprint(menu_public_bp)
    app.register_blueprint(menu_bp, url_prefix="/panel/menu")

    # Şablonlarda kullanılacak yardımcılar
    from datetime import datetime
    import utils
    import profit_report

    from routes.admin import is_admin
    from flask_login import current_user

    def csrf_token():
        token = session.get("_csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["_csrf_token"] = token
        return token

    @app.before_request
    def protect_forms():
        if request.method != "POST" or request.path.startswith("/webhooks/") or request.path == "/payment/paytr/callback" \
                or request.path.startswith("/wallet/v1/"):
            return None
        sent = request.form.get("_csrf_token") or request.headers.get("X-CSRF-Token", "")
        if not secrets.compare_digest(str(session.get("_csrf_token", "")), str(sent)):
            abort(400)
        return None

    # Demo hesapta platformlara giden ve hesabı değiştiren işlemler kapalı.
    DEMO_ALLOWED_POST = {
        "auth.logout", "dashboard.product_costs", "dashboard.product_cost_entry",
        "dashboard.monthly_expenses", "dashboard.delete_monthly_expense",
        "prices.index",      # demo hesapta market bağlı olmadığı için yalnız örnek ekran çalışır, platforma bir şey gitmez
    }
    DEMO_ACCEPT_ENDPOINTS = {"dashboard.update_trendyolgo_order", "dashboard.update_migros_order"}

    @app.before_request
    def demo_guard():
        from flask import flash, redirect, url_for
        if request.method != "POST" or not getattr(current_user, "is_authenticated", False):
            return None
        if not getattr(current_user, "is_demo", False):
            return None
        endpoint = request.endpoint or ""
        if endpoint in DEMO_ALLOWED_POST:
            return None
        if endpoint in DEMO_ACCEPT_ENDPOINTS:
            import demo
            from models import Order
            order = db.session.get(Order, (request.view_args or {}).get("order_id"))
            if order and order.user_id == current_user.id:
                order.status = demo.DEMO_ACCEPT_STATUS.get(order.platform, "Approved")
                db.session.commit()
                flash(f"#{order.order_number} kabul edildi. (Demo: gerçek hesapta bu işlem platforma iletilir.)", "success")
            return redirect(request.form.get("return_path") or url_for("dashboard.active_orders"))
        flash("Demo hesapta bu işlem kapalı. Kendi hesabını açarak tüm özellikleri kullanabilirsin.", "info")
        return redirect(request.referrer or url_for("dashboard.index"))

    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        # Kasada kart okutma ekranı kamerayı kullanır; diğer sayfalarda kapalı.
        camera = "(self)" if request.endpoint == "loyalty.scan" else "()"
        response.headers.setdefault("Permissions-Policy", f"camera={camera}, microphone=(), geolocation=()")
        if request.is_secure:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        # Panel sayfaları kişiye özel ve canlı: tarayıcı (özellikle mobil) eski kopyayı göstermesin.
        if request.blueprint in ("dashboard", "adisyo", "loyalty", "loyalty_public", "stock", "stock_public",
                                 "menu", "menu_public", "prices") \
                and response.mimetype == "text/html":
            response.headers["Cache-Control"] = "no-store"
        return response

    app.jinja_env.filters["yerel"] = utils.to_local
    app.jinja_env.filters["para"] = utils.money_text
    app.jinja_env.globals["platform_mark"] = utils.platform_mark
    app.jinja_env.globals["platform_label"] = utils.platform_label

    @app.context_processor
    def inject_helpers():
        dashboard_latest_order_id = None  # bilinmiyorsa sipariş uyarısı geçmişi göstermez
        loyalty_active = False
        menu_active = False
        market_active = False
        if current_user.is_authenticated and request.blueprint in ("dashboard", "adisyo", "loyalty", "stock", "menu", "prices",
                                                                   "referral", "branches"):
            from models import Integration
            market_active = db.session.query(Integration.id).filter_by(
                user_id=current_user.id, platform="trendyolgo_market", is_active=True).first() is not None
        if current_user.is_authenticated and request.blueprint in ("dashboard", "adisyo", "loyalty", "stock", "menu", "prices"):
            from models import LoyaltyProgram, MenuTable
            loyalty_active = db.session.query(LoyaltyProgram.id).filter_by(
                user_id=current_user.id, is_active=True).first() is not None
            menu_active = db.session.query(MenuTable.id).filter_by(user_id=current_user.id).first() is not None
        if current_user.is_authenticated and request.blueprint in ("dashboard", "adisyo", "loyalty", "stock", "menu", "branches", "admin", "prices"):
            from sqlalchemy import func
            from models import Order
            dashboard_latest_order_id = (
                db.session.query(func.max(Order.id))
                .filter_by(user_id=current_user.id)
                .scalar()
                or 0
            )
        return {
            "now": datetime.utcnow,
            "loyalty_active": loyalty_active,
            "menu_active": menu_active,
            "market_active": market_active,
            "status_label": utils.status_label,
            "status_color": utils.status_color,
            "platform_label": utils.platform_label,
            "bot_username": app.config.get("TELEGRAM_BOT_USERNAME", ""),
            "user_is_admin": is_admin(current_user),
            "is_pro_user": lambda user=None: bool(getattr(user or current_user, "is_pro_active", False)),
            "user_can_whatsapp": lambda user=None: bool(getattr(user or current_user, "has_whatsapp_access", False)),
            "user_can_multi_platform": lambda user=None: bool(getattr(user or current_user, "has_multi_platform_access", False)),
            "company": {
                "legal_name": app.config.get("COMPANY_LEGAL_NAME", "SiparişGeldi"),
                "brand_name": app.config.get("COMPANY_BRAND_NAME", "SiparişGeldi"),
                "address": app.config.get("COMPANY_ADDRESS", ""),
                "phone": app.config.get("COMPANY_PHONE", ""),
                "email": app.config.get("COMPANY_EMAIL", ""),
                "tax_office": app.config.get("COMPANY_TAX_OFFICE", ""),
                "tax_number": app.config.get("COMPANY_TAX_NUMBER", ""),
            },
            "csrf_token": csrf_token,
            "trial_days": int(app.config.get("TRIAL_DAYS", 0) or 0),
            "google_login_enabled": bool(app.config.get("GOOGLE_CLIENT_ID") and app.config.get("GOOGLE_CLIENT_SECRET")),
            "pro_prices": _pro_prices(app.config),
            "tl_amount": profit_report.tl,
            "mail_configured": bool(app.config.get("SMTP_HOST")),
            "dashboard_latest_order_id": dashboard_latest_order_id,
        }

    # Tabloları oluştur + hafif şema güncellemeleri (mevcut Postgres'e yeni kolon)
    with app.app_context():
        db.create_all()
        _ensure_schema()

    # Arka plan zamanlayıcı (dev: web süreci içinde)
    should_start = app.config.get("RUN_SCHEDULER", True) if start_scheduler is None else start_scheduler
    if should_start:
        from worker import start_scheduler as _start
        _start(app)

    return app


if __name__ == "__main__":
    application = create_app()
    application.run(host="0.0.0.0", port=5000, debug=True, use_reloader=False)
