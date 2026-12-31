"""Veritabanı modelleri — çok kullanıcılı SaaS."""
import secrets
from datetime import datetime
from flask_login import UserMixin
from sqlalchemy.orm import validates
from werkzeug.security import generate_password_hash, check_password_hash

from extensions import db, login_manager
import security


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id            = db.Column(db.Integer, primary_key=True)
    email         = db.Column(db.String(120), unique=True, nullable=False, index=True)
    name          = db.Column(db.String(100), nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    plan          = db.Column(db.String(20), default="free")   # free | pro
    pro_started_at = db.Column(db.DateTime)
    pro_expires_at = db.Column(db.DateTime)
    pro_expiry_notice_sent_on = db.Column(db.Date)
    is_trial = db.Column(db.Boolean, default=False)          # Pro süresi deneme mi?
    email_verified_at = db.Column(db.DateTime)
    is_demo = db.Column(db.Boolean, default=False, index=True)  # geçici demo hesabı
    google_sub = db.Column(db.String(64), unique=True, index=True)  # Google hesabı kimliği (Google ile giriş)
    feature_whatsapp = db.Column(db.Boolean, default=False)
    feature_multi_platform = db.Column(db.Boolean, default=False)
    is_active     = db.Column(db.Boolean, default=True)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)

    # Merkezi Telegram botu bağlama
    telegram_chat_id   = db.Column(db.String(50))                 # /start ile yakalanır
    telegram_link_token = db.Column(db.String(64), unique=True, index=True)

    # WhatsApp (Meta Cloud API) ve kanal tercihi
    whatsapp_number     = db.Column(db.String(30))
    notification_channel = db.Column(db.String(20), default="telegram")  # telegram | whatsapp | both
    whatsapp_last_status = db.Column(db.String(30))
    whatsapp_last_status_at = db.Column(db.DateTime)
    whatsapp_last_message_id = db.Column(db.String(200))
    whatsapp_last_error = db.Column(db.String(300))
    order_popup_sound_enabled = db.Column(db.Boolean, default=False)
    order_popup_sound = db.Column(db.String(20), default="classic")
    receipt_width = db.Column(db.String(10), default="80mm")
    receipt_footer = db.Column(db.String(300))   # her fişin en altına basılan kısa not (ör. iletişim)

    integrations = db.relationship("Integration", backref="user", lazy=True, cascade="all, delete-orphan")
    orders       = db.relationship("Order", backref="user", lazy=True, cascade="all, delete-orphan")

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def ensure_link_token(self):
        if not self.telegram_link_token:
            self.telegram_link_token = secrets.token_urlsafe(24)
        return self.telegram_link_token

    @property
    def email_verified(self) -> bool:
        return bool(self.email_verified_at)

    @property
    def is_trial_active(self) -> bool:
        return bool(self.is_trial and self.is_pro_active)

    @property
    def telegram_connected(self) -> bool:
        return bool(self.telegram_chat_id)

    @property
    def has_whatsapp_access(self) -> bool:
        return self.is_pro_active or bool(self.feature_whatsapp and not self.pro_expires_at)

    @property
    def has_multi_platform_access(self) -> bool:
        return self.is_pro_active or bool(self.feature_multi_platform and not self.pro_expires_at)

    @property
    def is_pro_active(self) -> bool:
        return ((self.plan or "free").lower() == "pro" and
                (not self.pro_expires_at or self.pro_expires_at > datetime.utcnow()))

    def __repr__(self):
        return f"<User {self.email}>"


class Integration(db.Model):
    """Her kullanıcının her platform için bağlantı bilgileri."""
    __tablename__ = "integrations"

    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    platform   = db.Column(db.String(30), nullable=False)   # trendyolgo | migros | getir | trendyol_marketplace | hepsiburada | yemeksepeti
    is_active  = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # TrendyolGo (secret'lar şifreli saklanır — _ ile başlayan kolonlar)
    tgo_supplier_id = db.Column(db.String(50))
    tgo_store_id    = db.Column(db.String(50))
    _tgo_api_key    = db.Column("tgo_api_key", db.String(512))
    _tgo_api_secret = db.Column("tgo_api_secret", db.String(512))

    # Migros Yemek (webhook tabanlı). Secret key FİRMA bazında olduğu için burada
    # tutulmaz (global config). Burada restoran bazlı api key + store/zincir id.
    _migros_api_key    = db.Column("migros_api_key", db.String(512))
    _migros_secret_key = db.Column("migros_secret_key", db.String(512))  # kullanılmıyor (geriye dönük)
    migros_store_id    = db.Column(db.String(50), index=True)   # webhook eşleştirme anahtarı
    migros_group_id    = db.Column(db.String(50))               # zincir/marka id
    migros_warehouse_id = db.Column(db.String(50))
    webhook_token      = db.Column(db.String(64), unique=True)

    getir_restaurant_id = db.Column(db.String(50), index=True)
    getir_restaurant_name = db.Column(db.String(120))
    _getir_restaurant_secret_key = db.Column("getir_restaurant_secret_key", db.String(512))

    tmp_supplier_id = db.Column(db.String(50))
    tmp_integration_ref = db.Column(db.String(120))
    _tmp_api_key = db.Column("tmp_api_key", db.String(512))
    _tmp_api_secret = db.Column("tmp_api_secret", db.String(512))

    hb_merchant_id = db.Column(db.String(80), index=True)
    hb_username = db.Column(db.String(120))
    _hb_service_key = db.Column("hb_service_key", db.String(512))
    hb_environment = db.Column(db.String(20), default="live")  # test | live
    hb_auto_packaging = db.Column(db.Boolean, default=False)

    # Yemeksepeti (webhook + Partner API)
    ys_chain_id = db.Column(db.String(100), index=True)
    ys_store_id = db.Column(db.String(100), index=True)
    ys_vendor_id = db.Column(db.String(100), index=True)
    ys_environment = db.Column(db.String(20), default="live")
    _ys_client_id = db.Column("ys_client_id", db.String(512))
    _ys_client_secret = db.Column("ys_client_secret", db.String(512))
    ys_mode = db.Column(db.String(20), default="pos")             # pos (Delivery Hero) | posentegra
    pe_restaurant_id = db.Column(db.String(100), index=True)      # PosEntegra restoran kimliği
    _pe_api_key = db.Column("pe_api_key", db.String(512))         # boşsa SiparişGeldi'nin ortak anahtarı

    # Bildirim tercihleri
    notify_new_order      = db.Column(db.Boolean, default=True)
    notify_status_change  = db.Column(db.Boolean, default=True)
    notify_cancel         = db.Column(db.Boolean, default=True)
    notify_daily_report   = db.Column(db.Boolean, default=True)
    notify_weekly_report  = db.Column(db.Boolean, default=True)
    notify_monthly_report = db.Column(db.Boolean, default=True)

    # Son senkron durumu (teşhis için)
    last_sync_at    = db.Column(db.DateTime)
    last_error      = db.Column(db.String(300))

    __table_args__ = (
        db.UniqueConstraint("user_id", "platform", name="uq_user_platform"),
    )

    # --- Şifreli alan erişimcileri ---
    @property
    def tgo_api_key(self):
        return security.decrypt(self._tgo_api_key)

    @tgo_api_key.setter
    def tgo_api_key(self, value):
        self._tgo_api_key = security.encrypt(value)

    @property
    def tgo_api_secret(self):
        return security.decrypt(self._tgo_api_secret)

    @tgo_api_secret.setter
    def tgo_api_secret(self, value):
        self._tgo_api_secret = security.encrypt(value)

    @property
    def migros_api_key(self):
        return security.decrypt(self._migros_api_key)

    @migros_api_key.setter
    def migros_api_key(self, value):
        self._migros_api_key = security.encrypt(value)

    @property
    def migros_secret_key(self):
        return security.decrypt(self._migros_secret_key)

    @migros_secret_key.setter
    def migros_secret_key(self, value):
        self._migros_secret_key = security.encrypt(value)

    @property
    def getir_restaurant_secret_key(self):
        return security.decrypt(self._getir_restaurant_secret_key)

    @getir_restaurant_secret_key.setter
    def getir_restaurant_secret_key(self, value):
        self._getir_restaurant_secret_key = security.encrypt(value)

    @property
    def tmp_api_key(self):
        return security.decrypt(self._tmp_api_key)

    @tmp_api_key.setter
    def tmp_api_key(self, value):
        self._tmp_api_key = security.encrypt(value)

    @property
    def tmp_api_secret(self):
        return security.decrypt(self._tmp_api_secret)

    @tmp_api_secret.setter
    def tmp_api_secret(self, value):
        self._tmp_api_secret = security.encrypt(value)

    @property
    def hb_service_key(self):
        return security.decrypt(self._hb_service_key)

    @hb_service_key.setter
    def hb_service_key(self, value):
        self._hb_service_key = security.encrypt(value)

    @property
    def ys_client_id(self):
        return security.decrypt(self._ys_client_id)

    @ys_client_id.setter
    def ys_client_id(self, value):
        self._ys_client_id = security.encrypt(value)

    @property
    def ys_client_secret(self):
        return security.decrypt(self._ys_client_secret)

    @ys_client_secret.setter
    def ys_client_secret(self, value):
        self._ys_client_secret = security.encrypt(value)

    @property
    def pe_api_key(self):
        return security.decrypt(self._pe_api_key)

    @pe_api_key.setter
    def pe_api_key(self, value):
        self._pe_api_key = security.encrypt(value)

    @property
    def uses_posentegra(self):
        return (self.ys_mode or "pos") == "posentegra"

    def __repr__(self):
        return f"<Integration user={self.user_id} platform={self.platform}>"


class AdisyoConnection(db.Model):
    __tablename__ = "adisyo_connections"

    id = db.Column(db.Integer, primary_key=True)
    integration_id = db.Column(db.Integer, db.ForeignKey("integrations.id"), unique=True, nullable=False)
    integration = db.relationship("Integration", backref=db.backref("adisyo_connection", uselist=False, cascade="all, delete-orphan"))
    restaurant_name = db.Column(db.String(120), nullable=False)
    consumer = db.Column(db.String(120), nullable=False)
    _api_key = db.Column("api_key", db.Text, nullable=False)
    _api_secret = db.Column("api_secret", db.Text, nullable=False)
    next_request_at = db.Column(db.DateTime)

    @property
    def api_key(self):
        return security.decrypt(self._api_key)

    @api_key.setter
    def api_key(self, value):
        self._api_key = security.encrypt(value)

    @property
    def api_secret(self):
        return security.decrypt(self._api_secret)

    @api_secret.setter
    def api_secret(self, value):
        self._api_secret = security.encrypt(value)


class AdisyoReport(db.Model):
    __tablename__ = "adisyo_reports"

    id = db.Column(db.Integer, primary_key=True)
    connection_id = db.Column(db.Integer, db.ForeignKey("adisyo_connections.id"), nullable=False)
    connection = db.relationship("AdisyoConnection", backref=db.backref("reports", cascade="all, delete-orphan"))
    day = db.Column(db.Date, nullable=False)
    state = db.Column(db.String(20), default="queued", nullable=False)
    page = db.Column(db.Integer, default=1, nullable=False)
    attempts = db.Column(db.Integer, default=0, nullable=False)
    rows_json = db.Column(db.Text, default="{}", nullable=False)
    summary_json = db.Column(db.Text)
    error = db.Column(db.String(300))
    send_requested = db.Column(db.Boolean, default=False, nullable=False)
    notification_status = db.Column(db.String(30))
    # Son okuma turunun başladığı an (UTC). Gün bittikten sonra başlayan tur = kesin rapor.
    started_at = db.Column(db.DateTime)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("connection_id", "day", name="uq_adisyo_report_day"),)


class Order(db.Model):
    """Gelen tüm siparişlerin kaydı."""
    __tablename__ = "orders"

    id             = db.Column(db.Integer, primary_key=True)
    user_id        = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    platform       = db.Column(db.String(30), nullable=False)
    external_id    = db.Column(db.String(100), nullable=False)
    order_number   = db.Column(db.String(50))
    status         = db.Column(db.String(30))
    total_price    = db.Column(db.Float, default=0)
    payment_type   = db.Column(db.String(50))
    app_source     = db.Column(db.String(30))
    customer_note  = db.Column(db.String(500))
    raw_json       = db.Column(db.Text)
    notified_statuses = db.Column(db.String(200), default="")
    active_hidden_at = db.Column(db.DateTime, nullable=True)
    created_at     = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    updated_at     = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("user_id", "platform", "external_id", name="uq_user_platform_order"),
    )

    @validates("order_number", "status", "payment_type", "app_source", "customer_note", "external_id")
    def _fit_column(self, key, value):
        """Platformdan gelen metin kolondan uzunsa kırp: PostgreSQL aksi halde siparişi hiç kaydetmez."""
        if value is None:
            return None
        return str(value)[:self.__table__.c[key].type.length]

    def is_status_notified(self, status: str) -> bool:
        return status in (self.notified_statuses or "").split(",")

    def mark_status_notified(self, status: str):
        sent = set(filter(None, (self.notified_statuses or "").split(",")))
        sent.add(status)
        self.notified_statuses = ",".join(sent)

    def __repr__(self):
        return f"<Order {self.platform}#{self.order_number}>"


class ProductCost(db.Model):
    """Kullanıcının ürün başına girdiği birim maliyet."""
    __tablename__ = "product_costs"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    platform = db.Column(db.String(30), nullable=False)
    product_key = db.Column(db.String(180), nullable=False)
    product_name = db.Column(db.String(180), nullable=False)
    unit_cost = db.Column(db.Float, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("user_id", "platform", "product_key", name="uq_product_cost"),)


class ProductAlias(db.Model):
    """Platformlarda farklı adla gelen aynı ürünü tek ana ada bağlar (rapor/maliyet için)."""
    __tablename__ = "product_aliases"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    alias_key = db.Column(db.String(180), nullable=False)       # normalize edilmiş platform adı
    alias_name = db.Column(db.String(180), nullable=False)      # görünen platform adı
    canonical_name = db.Column(db.String(180), nullable=False)  # ana ürün adı
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("user_id", "alias_key", name="uq_product_alias"),)


class PlatformExpense(db.Model):
    """Platforma ve döneme bağlı paketleme/diğer gider toplamı."""
    __tablename__ = "platform_expenses"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    platform = db.Column(db.String(30), nullable=False)
    name = db.Column(db.String(120), nullable=False)
    amount = db.Column(db.Float, nullable=False, default=0)
    expense_type = db.Column(db.String(20), nullable=False, default="fixed")  # fixed | per_order
    day_from = db.Column(db.Date, nullable=False)
    day_to = db.Column(db.Date, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class DailyAdvertisingExpense(db.Model):
    """Kullanıcının belirli bir gün için girdiği reklam gideri."""
    __tablename__ = "daily_advertising_expenses"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    day = db.Column(db.Date, nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("user_id", "day", name="uq_user_daily_advertising_expense"),)


class MonthlyExpense(db.Model):
    """Kullanıcının ay bazında tuttuğu kira, personel ve benzeri sabit gider."""
    __tablename__ = "monthly_expenses"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    month = db.Column(db.Date, nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    amount = db.Column(db.Float, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("user_id", "month", "name", name="uq_user_monthly_expense"),)


class PlatformCommission(db.Model):
    """Kullanıcının platform için belirlediği komisyon oranı."""
    __tablename__ = "platform_commissions"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    platform = db.Column(db.String(30), nullable=False)
    percentage = db.Column(db.Float, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("user_id", "platform", name="uq_platform_commission"),)


class Payment(db.Model):
    __tablename__ = "payments"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    merchant_oid = db.Column(db.String(64), unique=True, nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False)
    period = db.Column(db.String(10), default="monthly")   # monthly | yearly
    currency = db.Column(db.String(3), default="TRY")
    status = db.Column(db.String(20), default="pending", nullable=False)
    reference = db.Column(db.String(120))
    failure_reason = db.Column(db.String(300))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ReferralCode(db.Model):
    """İşletmenin kalıcı davet kodu. (users tablosunu kilitlememek için yabancı anahtar yok.)"""
    __tablename__ = "referral_codes"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, unique=True, nullable=False, index=True)
    code = db.Column(db.String(20), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Referral(db.Model):
    """Davetle gelen kayıt; hediye ilk ödemede bir kez verilir."""
    __tablename__ = "referrals"
    id = db.Column(db.Integer, primary_key=True)
    referrer_id = db.Column(db.Integer, nullable=False, index=True)
    invited_id = db.Column(db.Integer, unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    rewarded_at = db.Column(db.DateTime)
    referrer_days = db.Column(db.Integer, default=0)
    invited_days = db.Column(db.Integer, default=0)


class MarketPriceItem(db.Model):
    """Marketin "Günün fiyatları" listesine seçtiği ürün (yabancı anahtar yok)."""
    __tablename__ = "market_price_items"
    __table_args__ = (db.UniqueConstraint("user_id", "barcode", name="uq_market_price_item"),)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    barcode = db.Column(db.String(60), nullable=False)
    title = db.Column(db.String(200))
    category_id = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class MarketPriceLog(db.Model):
    """Platforma gönderilen her fiyat ve aç/kapat işlemi; sonuç platformdan sonradan öğrenilir."""
    __tablename__ = "market_price_logs"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    barcode = db.Column(db.String(60), nullable=False)
    title = db.Column(db.String(200))
    kind = db.Column(db.String(10), default="price")      # price | on | off
    old_price = db.Column(db.Float)
    new_price = db.Column(db.Float)
    batch_id = db.Column(db.String(120), index=True)
    status = db.Column(db.String(10), default="sent")     # sent | ok | failed
    reason = db.Column(db.String(300))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class AppState(db.Model):
    """Basit anahtar-değer durum saklama (ör. Telegram getUpdates offset)."""
    __tablename__ = "app_state"

    key   = db.Column(db.String(50), primary_key=True)
    value = db.Column(db.String(255))

    @staticmethod
    def get(key: str, default: str = None) -> str:
        row = db.session.get(AppState, key)
        return row.value if row else default

    @staticmethod
    def set(key: str, value: str):
        row = db.session.get(AppState, key)
        if row:
            row.value = str(value)
        else:
            db.session.add(AppState(key=key, value=str(value)))
        db.session.commit()


class LoyaltyProgram(db.Model):
    """İşletmenin damga kartı programı (QR/NFC ile katılım, kasada onay)."""
    __tablename__ = "loyalty_programs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), unique=True, nullable=False)
    token = db.Column(db.String(24), unique=True, nullable=False, index=True)  # QR/NFC bağlantısındaki kod
    name = db.Column(db.String(80), nullable=False)               # müşteriye görünen işletme adı
    reward = db.Column(db.String(80), nullable=False, default="1 kahve bedava")
    stamps_required = db.Column(db.Integer, nullable=False, default=6)
    welcome_stamps = db.Column(db.Integer, nullable=False, default=2)
    stamps_per_visit = db.Column(db.Integer, nullable=False, default=1)
    cooldown_minutes = db.Column(db.Integer, nullable=False, default=30)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    # Apple Cüzdan bildirimleri
    notify_enabled = db.Column(db.Boolean, default=True)            # gelmeyene hatırlatma
    notify_inactive_days = db.Column(db.Integer, default=7)         # kaç gün gelmeyene
    notify_min_hours = db.Column(db.Integer, default=24)            # kişi başı iki bildirim arası en az
    notify_max_reminders = db.Column(db.Integer, default=3)         # ziyaret gelene kadar en fazla hatırlatma
    order_stamps_enabled = db.Column(db.Boolean, default=False)     # paket fişine tek kullanımlık damga QR'ı
    order_claim_days = db.Column(db.Integer, default=3)             # fiş QR'ı kaç gün geçerli
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship("User", backref=db.backref("loyalty_program", uselist=False, cascade="all, delete-orphan"))


class LoyaltyCustomer(db.Model):
    __tablename__ = "loyalty_customers"

    id = db.Column(db.Integer, primary_key=True)
    program_id = db.Column(db.Integer, db.ForeignKey("loyalty_programs.id"), nullable=False, index=True)
    name = db.Column(db.String(60), nullable=False)
    phone = db.Column(db.String(15), nullable=False)               # 5XXXXXXXXX
    stamps = db.Column(db.Integer, nullable=False, default=0)       # karttaki güncel damga
    lifetime_stamps = db.Column(db.Integer, nullable=False, default=0)
    rewards_redeemed = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_visit_at = db.Column(db.DateTime)
    wallet_message = db.Column(db.String(200))                      # Cüzdan kartındaki son mesaj
    wallet_message_at = db.Column(db.DateTime)                      # son bildirim zamanı
    reminders_since_visit = db.Column(db.Integer, default=0)

    program = db.relationship("LoyaltyProgram", backref=db.backref("customers", lazy="dynamic", cascade="all, delete-orphan"))
    __table_args__ = (db.UniqueConstraint("program_id", "phone", name="uq_loyalty_program_phone"),)


class LoyaltyRequest(db.Model):
    """Damga isteği (kasada onay bekler) ya da ödül kullanımı kaydı."""
    __tablename__ = "loyalty_requests"

    id = db.Column(db.Integer, primary_key=True)
    program_id = db.Column(db.Integer, db.ForeignKey("loyalty_programs.id"), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("loyalty_customers.id"), nullable=False, index=True)
    kind = db.Column(db.String(10), nullable=False)     # welcome | visit | reward
    stamps = db.Column(db.Integer, nullable=False)       # ödülde eksi
    status = db.Column(db.String(10), nullable=False, default="pending", index=True)  # pending|approved|rejected|expired
    code = db.Column(db.String(3), nullable=False, default="000")  # kasada eşleştirmek için 3 haneli kod
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    decided_at = db.Column(db.DateTime)

    customer = db.relationship("LoyaltyCustomer", backref=db.backref("requests", lazy="dynamic", cascade="all, delete-orphan"))



class LoyaltyOrderClaim(db.Model):
    """Paket siparişi fişindeki tek kullanımlık QR ile alınan damga (sipariş başına bir kez)."""
    __tablename__ = "loyalty_order_claims"

    id = db.Column(db.Integer, primary_key=True)
    program_id = db.Column(db.Integer, db.ForeignKey("loyalty_programs.id"), nullable=False, index=True)
    order_id = db.Column(db.Integer, nullable=False, unique=True)   # FK yok: sipariş silinse de tekrar kullanılamasın
    customer_id = db.Column(db.Integer, db.ForeignKey("loyalty_customers.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    customer = db.relationship("LoyaltyCustomer", backref=db.backref("order_claims", lazy="dynamic", cascade="all, delete-orphan"))


class LoyaltyCardStyle(db.Model):
    """Apple Cüzdan kartının görünümü: tema ve işletme logosu (yabancı anahtar yok)."""
    __tablename__ = "loyalty_card_styles"

    id = db.Column(db.Integer, primary_key=True)
    program_id = db.Column(db.Integer, unique=True, nullable=False, index=True)
    theme = db.Column(db.String(20), nullable=False, default="klasik")
    until = db.Column(db.DateTime)                      # mevsimlik tema bu anda klasiğe döner (UTC)
    logo = db.Column(db.LargeBinary)                    # PNG, en çok 480x150
    changed_at = db.Column(db.DateTime, default=datetime.utcnow)


class LoyaltyGame(db.Model):
    """Damga kartı oyunu ayarı: kazananın kartı tamamlanır (yabancı anahtar yok)."""
    __tablename__ = "loyalty_games"

    id = db.Column(db.Integer, primary_key=True)
    program_id = db.Column(db.Integer, unique=True, nullable=False, index=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    difficulty = db.Column(db.Integer, nullable=False, default=2)      # 1 zor | 2 çok zor | 3 efsane
    weekly_limit = db.Column(db.Integer, nullable=False, default=3)    # haftada en çok kaç kazanan


class LoyaltyPlay(db.Model):
    """Müşterinin oyun hakkı: günde bir kez (yabancı anahtar yok)."""
    __tablename__ = "loyalty_plays"
    __table_args__ = (db.UniqueConstraint("program_id", "customer_id", "day", name="uq_loyalty_play_day"),)

    id = db.Column(db.Integer, primary_key=True)
    program_id = db.Column(db.Integer, nullable=False, index=True)
    customer_id = db.Column(db.Integer, nullable=False, index=True)
    day = db.Column(db.String(10), nullable=False)                     # Türkiye günü, 2026-12-29
    seed = db.Column(db.String(24), nullable=False)
    difficulty = db.Column(db.Integer, nullable=False, default=2)
    result = db.Column(db.String(6), nullable=False, default="open")   # open | won | lost
    cups = db.Column(db.Integer, nullable=False, default=0)            # tutturulan bardak
    stamps = db.Column(db.Integer, nullable=False, default=0)          # kazanınca eklenen damga
    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    finished_at = db.Column(db.DateTime, index=True)


class WalletRegistration(db.Model):
    """Apple Cüzdan'a eklenmiş damga kartı: hangi iPhone, hangi bildirim adresi."""
    __tablename__ = "wallet_registrations"

    id = db.Column(db.Integer, primary_key=True)
    device_id = db.Column(db.String(128), nullable=False, index=True)
    push_token = db.Column(db.String(200), nullable=False)
    serial = db.Column(db.String(40), nullable=False, index=True)
    customer_id = db.Column(db.Integer, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint("device_id", "serial", name="uq_wallet_device_serial"),)


# ── Günlük stok sayımı ──────────────────────────────────────────────────────

class StockSetting(db.Model):
    """İşletmenin sayım bağlantısı (baristalar hesapsız girer) ve isteğe bağlı PIN."""
    __tablename__ = "stock_settings"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), unique=True, nullable=False)
    token = db.Column(db.String(24), unique=True, nullable=False, index=True)
    pin_hash = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class StockCategory(db.Model):
    __tablename__ = "stock_categories"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(60), nullable=False)
    sort = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    items = db.relationship("StockItem", backref="category", lazy="dynamic", cascade="all, delete-orphan",
                            order_by="StockItem.sort, StockItem.id")


class StockItem(db.Model):
    __tablename__ = "stock_items"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    category_id = db.Column(db.Integer, db.ForeignKey("stock_categories.id"), nullable=False, index=True)
    name = db.Column(db.String(80), nullable=False)
    unit = db.Column(db.String(20), nullable=False, default="adet")
    min_stock = db.Column(db.Float)                       # boş = uyarı yok
    sort = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class StockCount(db.Model):
    __tablename__ = "stock_counts"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    count_date = db.Column(db.Date, nullable=False, index=True)
    counted_by = db.Column(db.String(60), nullable=False)
    note = db.Column(db.String(500))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    edited_at = db.Column(db.DateTime)
    edited_by = db.Column(db.String(60))

    lines = db.relationship("StockCountLine", backref="count", lazy="dynamic", cascade="all, delete-orphan",
                            order_by="StockCountLine.id")


class StockCountLine(db.Model):
    """Sayımdaki bir ürün. Ad, birim ve min. stok o anki haliyle saklanır (geçmiş bozulmasın)."""
    __tablename__ = "stock_count_lines"

    id = db.Column(db.Integer, primary_key=True)
    count_id = db.Column(db.Integer, db.ForeignKey("stock_counts.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer, index=True)            # ürün silinse de satır kalır
    category_name = db.Column(db.String(60), nullable=False)
    item_name = db.Column(db.String(80), nullable=False)
    unit = db.Column(db.String(20), nullable=False)
    min_stock = db.Column(db.Float)
    prev_qty = db.Column(db.Float)                         # bir önceki sayımda sayılan
    received = db.Column(db.Float)                         # bugün gelen
    counted = db.Column(db.Float)                          # şu an sayılan (boş = sayılmadı)
    note = db.Column(db.String(200))

    @property
    def used(self):
        if self.counted is None or self.prev_qty is None:
            return None
        return round(self.prev_qty + (self.received or 0) - self.counted, 3)

    @property
    def diff(self):
        """Önceki sayıma göre değişim: şimdi sayılan − önceki sayılan (eksi = azalmış)."""
        if self.counted is None or self.prev_qty is None:
            return None
        return round(self.counted - self.prev_qty, 3)

    @property
    def needs_order(self):
        return self.counted is not None and self.min_stock is not None and self.counted <= self.min_stock


# ── QR menü ve masadan sipariş ──────────────────────────────────────────────

class MenuSetting(db.Model):
    __tablename__ = "menu_settings"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), unique=True, nullable=False)
    token = db.Column(db.String(24), unique=True, nullable=False, index=True)   # sadece görüntüleme bağlantısı
    title = db.Column(db.String(80))                          # müşteriye görünen işletme adı
    welcome = db.Column(db.String(200))                        # menünün üstündeki kısa yazı
    ordering_open = db.Column(db.Boolean, nullable=False, default=True)
    accent = db.Column(db.String(9), default="#1E5B47")
    adisyo_synced_at = db.Column(db.DateTime)
    adisyo_send = db.Column(db.String(10), default="off")      # off | accept (Hazırlanıyor'a basınca açık hesaba yaz)
    adisyo_tables = db.Column(db.Text)                          # son çekilen Adisyo masa listesi (JSON)
    calls_open = db.Column(db.Boolean, default=True)            # masadan "Garson çağır / Hesabı iste"
    hide_sold_out = db.Column(db.Boolean, default=False)        # tükenen ürünler müşteri menüsünde gizlensin
    contact_phone = db.Column(db.String(20))                    # menüde "Ara / WhatsApp" için telefon (+905xx…)
    contact_call = db.Column(db.Boolean, default=True)          # "Ara" düğmesi
    contact_wa = db.Column(db.Boolean, default=True)            # "WhatsApp" düğmesi
    staff_tg_token = db.Column(db.String(40), unique=True, index=True)  # personel Telegram bağlama linki
    logo_image_id = db.Column(db.Integer)                       # menünün başındaki logo (MenuImage)
    suggest_on = db.Column(db.Boolean, default=True)            # sepette "Yanına ne iyi gider?" önerisi
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class StaffChat(db.Model):
    """Masa siparişi ve garson çağrısı bildirimlerini alan personel Telegram sohbeti (ciro/rapor gitmez)."""
    __tablename__ = "staff_chats"
    __table_args__ = (db.UniqueConstraint("user_id", "chat_id", name="uq_staff_chat"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    chat_id = db.Column(db.String(50), nullable=False)
    name = db.Column(db.String(80))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class MenuImage(db.Model):
    """Menü fotoğrafı: küçültülmüş WebP, veritabanında (Railway diski kalıcı değil)."""
    __tablename__ = "menu_images"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    data = db.Column(db.LargeBinary, nullable=False)
    mime = db.Column(db.String(20), nullable=False, default="image/webp")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class MenuCategory(db.Model):
    __tablename__ = "menu_categories"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(60), nullable=False)
    sort = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    adisyo_category_id = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    items = db.relationship("MenuItem", backref="category", lazy="dynamic", cascade="all, delete-orphan",
                            order_by="MenuItem.sort, MenuItem.id")


class MenuItem(db.Model):
    __tablename__ = "menu_items"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    category_id = db.Column(db.Integer, db.ForeignKey("menu_categories.id"), nullable=False, index=True)
    name = db.Column(db.String(80), nullable=False)
    description = db.Column(db.String(300))
    price = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    image_id = db.Column(db.Integer)
    is_active = db.Column(db.Boolean, nullable=False, default=True)      # menüde görünür
    is_available = db.Column(db.Boolean, nullable=False, default=True)   # tükendi değil
    sort = db.Column(db.Integer, nullable=False, default=0)
    adisyo_product_id = db.Column(db.Integer, index=True)
    adisyo_unit_id = db.Column(db.Integer)
    options = db.Column(db.Text)            # JSON: [{"name","multi","required","choices":[{"name","price"}]}]
    allergens = db.Column(db.String(200))   # virgüllü anahtarlar: "gluten,sut"
    calories = db.Column(db.Integer)        # kcal (porsiyon)
    info = db.Column(db.String(200))        # ek bilgi: gramaj, vegan, içindekiler…
    variant_of = db.Column(db.Integer, index=True)   # boy: bu ürün başka bir ürünün boyu (ör. Büyük)
    size_label = db.Column(db.String(30))            # boy adı: Küçük / Büyük / Double
    group_name = db.Column(db.String(80))            # boyları olan ürünün menüdeki adı (ör. Karamel Latte)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ShiftTask(db.Model):
    """Açılış / kapanış listesindeki bir iş (yabancı anahtar yok)."""
    __tablename__ = "shift_tasks"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    shift = db.Column(db.String(6), nullable=False)            # open | close
    section = db.Column(db.String(60), nullable=False, default="")
    name = db.Column(db.String(160), nullable=False)
    sort = db.Column(db.Integer, nullable=False, default=0)


class ShiftDay(db.Model):
    """Bir iş gününün açılışı ya da kapanışı: imza, not ve kasa sayımı."""
    __tablename__ = "shift_days"
    __table_args__ = (db.UniqueConstraint("user_id", "day", "shift", name="uq_shift_day"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    day = db.Column(db.Date, nullable=False, index=True)
    shift = db.Column(db.String(6), nullable=False)
    task_count = db.Column(db.Integer, nullable=False, default=0)   # o günkü madde sayısı
    cash = db.Column(db.Text)                                       # JSON: {"200": 3, …} adet
    cash_total = db.Column(db.Integer)                              # TL; boş = sayılmadı
    cash_by = db.Column(db.String(60))
    note = db.Column(db.String(500))
    signed_by = db.Column(db.String(60))
    signed_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ShiftCheck(db.Model):
    """Atılan bir tik. İşin adı o anki haliyle saklanır (liste değişse de geçmiş bozulmaz)."""
    __tablename__ = "shift_checks"
    __table_args__ = (db.UniqueConstraint("day_id", "task_id", name="uq_shift_check"),)

    id = db.Column(db.Integer, primary_key=True)
    day_id = db.Column(db.Integer, nullable=False, index=True)
    task_id = db.Column(db.Integer, nullable=False)
    section = db.Column(db.String(60), nullable=False, default="")
    name = db.Column(db.String(160), nullable=False)
    done_by = db.Column(db.String(60), nullable=False)
    done_at = db.Column(db.DateTime, default=datetime.utcnow)


class MenuPricePlan(db.Model):
    """QR menüde ileri tarihli fiyat değişikliği (yabancı anahtar yok)."""
    __tablename__ = "menu_price_plans"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    run_at = db.Column(db.DateTime, nullable=False, index=True)          # UTC
    changes = db.Column(db.Text, nullable=False)                         # JSON
    status = db.Column(db.String(10), nullable=False, default="pending") # pending | done | cancelled
    applied_at = db.Column(db.DateTime)
    applied_count = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class MenuTable(db.Model):
    __tablename__ = "menu_tables"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(40), nullable=False)          # "Masa 3", "Bahçe 1"
    code = db.Column(db.String(16), unique=True, nullable=False, index=True)
    sort = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    adisyo_table_id = db.Column(db.Integer)                   # Adisyo'daki masa (SaveOrder TableId)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class TableOrder(db.Model):
    __tablename__ = "table_orders"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    table_id = db.Column(db.Integer, index=True)
    table_name = db.Column(db.String(40), nullable=False)
    status = db.Column(db.String(12), nullable=False, default="new", index=True)  # new|preparing|served|cancelled
    note = db.Column(db.String(300))
    customer_name = db.Column(db.String(40))
    total = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    device = db.Column(db.String(32), index=True)
    adisyo_state = db.Column(db.String(10))                   # None | sending | sent | error
    adisyo_order_id = db.Column(db.String(40))
    adisyo_error = db.Column(db.String(200))
    adisyo_sent_at = db.Column(db.DateTime)
    paid_at = db.Column(db.DateTime, index=True)               # "Ödeme alındı" → masa hesabı kapandı
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)

    lines = db.relationship("TableOrderLine", backref="order", lazy="select", cascade="all, delete-orphan",
                            order_by="TableOrderLine.id")


class TableOrderLine(db.Model):
    __tablename__ = "table_order_lines"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("table_orders.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer)
    name = db.Column(db.String(160), nullable=False)       # "Latte · Yulaf sütü" (seçenekler dahil)
    price = db.Column(db.Numeric(10, 2), nullable=False)   # seçenek farkları dahil birim fiyat
    quantity = db.Column(db.Integer, nullable=False, default=1)


class TableCall(db.Model):
    """Masadan "Garson çağır" / "Hesabı iste"."""
    __tablename__ = "table_calls"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    table_id = db.Column(db.Integer, index=True)
    table_name = db.Column(db.String(40), nullable=False)
    kind = db.Column(db.String(10), nullable=False, default="garson")     # garson | hesap
    status = db.Column(db.String(10), nullable=False, default="open")     # open | done | cancelled
    device = db.Column(db.String(32), index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    done_at = db.Column(db.DateTime)



class BranchGroup(db.Model):
    """Çok şubeli işletme: merkez hesap (sahip) ve ayarları."""
    __tablename__ = "branch_groups"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), unique=True, nullable=False, index=True)
    daily_summary = db.Column(db.Boolean, default=True, nullable=False)   # 23:50'de tek toplam mesaj
    include_owner = db.Column(db.Boolean, default=True, nullable=False)   # merkezin kendi satışları da toplama girsin
    owner_label = db.Column(db.String(80))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    links = db.relationship("BranchLink", backref="group", lazy=True, cascade="all, delete-orphan")


class BranchLink(db.Model):
    """Merkeze bağlı (ya da davet edilmiş) şube hesabı."""
    __tablename__ = "branch_links"
    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey("branch_groups.id"), nullable=False, index=True)
    email = db.Column(db.String(120), nullable=False, index=True)        # davet edilen hesabın e-postası
    branch_id = db.Column(db.Integer, db.ForeignKey("users.id"), unique=True, index=True)  # kabul edince dolar
    label = db.Column(db.String(80))                                       # şube adı (ör. Kadıköy)
    status = db.Column(db.String(10), nullable=False, default="pending")  # pending | active
    token = db.Column(db.String(32), unique=True, nullable=False, default=lambda: secrets.token_urlsafe(16))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    accepted_at = db.Column(db.DateTime)
    __table_args__ = (db.UniqueConstraint("group_id", "email", name="uq_branch_group_email"),)


class PlatformReview(db.Model):
    """Platformdan çekilen müşteri değerlendirmesi/yorumu (şimdilik Trendyol Go Yemek)."""
    __tablename__ = "platform_reviews"
    __table_args__ = (db.UniqueConstraint("user_id", "platform", "review_id", name="uq_platform_review"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    platform = db.Column(db.String(30), nullable=False, default="trendyolgo")
    review_id = db.Column(db.String(80), nullable=False)
    order_number = db.Column(db.String(40))
    rating = db.Column(db.Float)
    flavor_score = db.Column(db.Float)
    service_score = db.Column(db.Float)
    delivery_score = db.Column(db.Float)
    comment = db.Column(db.Text)
    products = db.Column(db.String(500))
    reviewed_at = db.Column(db.DateTime, index=True)
    answer_text = db.Column(db.Text)
    answer_status = db.Column(db.String(30))          # WAITING_FOR_APPROVE | APPROVED | REJECTED
    answer_reject_reason = db.Column(db.String(120))
    answered_at = db.Column(db.DateTime)
    notified_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
