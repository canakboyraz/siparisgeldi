"""Tavsiye sistemi: bağlantı, kayıt eşleştirme, ilk ödemede tek seferlik hediye, kötüye kullanım sınırları."""
import re
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from flask import g

import referral
from app import create_app
from extensions import db
from integrations import paytr
from models import Payment, Referral, User


class TestConfig:
    TESTING = True
    SECRET_KEY = "test-only"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    RUN_SCHEDULER = False
    TRIAL_DAYS = 14
    PAYTR_MERCHANT_ID = "1"
    PAYTR_MERCHANT_KEY = "key"
    PAYTR_MERCHANT_SALT = "salt"


class ReferralTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig, start_scheduler=False)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.owner = self.make("Usta Kafe", "usta@kafe.com")
        self.owner_id = self.owner.id
        self.code = referral.code_for(self.owner)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def make(self, name, email, **kw):
        u = User(name=name, email=email, **kw)
        u.set_password("sifre12345")
        db.session.add(u)
        db.session.commit()
        return u

    def client(self):
        g.pop("_login_user", None)     # testler tek uygulama bağlamını paylaşıyor; oturum sızmasın
        return self.app.test_client()

    def signup(self, email, code=None, name="Ayşe Yılmaz"):
        c = self.client()
        if code:
            self.assertIn("/kayit", c.get(f"/davet/{code}").headers["Location"])
        page = c.get("/kayit").text
        token = re.search(r'name="_csrf_token" value="([^"]+)"', page).group(1)
        r = c.post("/kayit", data={"_csrf_token": token, "name": name, "email": email, "password": "sifre12345", "accept_terms": "1"})
        self.assertEqual(r.status_code, 302)
        return c, page, User.query.filter_by(email=email).first()

    def pay(self, user_id, oid, times=1):
        db.session.add(Payment(user_id=user_id, merchant_oid=oid, amount=250.0, period="monthly"))
        db.session.commit()
        sig = paytr._hmac(oid + "salt" + "success" + "25000", "key")
        for _ in range(times):
            r = self.client().post("/payment/paytr/callback", data={
                "merchant_oid": oid, "status": "success", "total_amount": "25000", "hash": sig})
            self.assertEqual(r.text, "OK")
        db.session.expire_all()

    def left(self, user_id):
        return round((db.session.get(User, user_id).pro_expires_at - datetime.utcnow()).total_seconds() / 86400)

    def test_code_is_stable(self):
        self.assertEqual(referral.code_for(self.owner), self.code)
        self.assertIsNone(referral.code_for(self.make("Demo", "demo@x.com", is_demo=True)))

    def test_invite_then_payment_rewards_both_once(self):
        c, page, user = self.signup("ayse@kafe.com", self.code.lower())
        uid = user.id
        self.assertIn("Usta Kafe", page)
        self.assertEqual(self.left(uid), 14)                       # kayıtta hediye yok
        self.assertIsNone(db.session.get(User, self.owner_id).pro_expires_at)
        self.pay(uid, "oid1", times=2)                             # aynı bildirim iki kez
        self.assertEqual(self.left(uid), 14 + 30 + 30)
        self.assertEqual(self.left(self.owner_id), 30)
        self.assertTrue(db.session.get(User, self.owner_id).is_pro_active)
        self.pay(uid, "oid2")                                      # ikinci ödeme hediye getirmez
        self.assertEqual(self.left(uid), 104)
        self.assertEqual(self.left(self.owner_id), 30)

    def test_signup_without_or_with_wrong_code(self):
        self.signup("a@b.com")
        self.signup("c@d.com", "YANLIS1")
        self.assertEqual(Referral.query.count(), 0)

    def test_cookie_is_used_once(self):
        c, _, _ = self.signup("a@b.com", self.code)
        self.assertIsNone(c.get_cookie(referral.COOKIE))

    def test_own_second_mailbox_is_not_counted(self):
        self.signup("usta+2@kafe.com", self.code)
        self.assertEqual(Referral.query.count(), 0)
        self.assertTrue(referral._same_mailbox("a.b@gmail.com", "ab+x@googlemail.com"))

    def test_same_telegram_gets_nothing(self):
        _, _, user = self.signup("a@b.com", self.code)
        uid = user.id
        user.telegram_chat_id = "55"
        db.session.get(User, self.owner_id).telegram_chat_id = "55"
        db.session.commit()
        self.pay(uid, "oid1")
        self.assertEqual(self.left(uid), 44)
        self.assertIsNone(db.session.get(User, self.owner_id).pro_expires_at)

    def test_existing_time_is_extended_and_unlimited_is_untouched(self):
        self.owner.plan, self.owner.pro_expires_at = "pro", datetime.utcnow() + timedelta(days=10)
        db.session.commit()
        _, _, user = self.signup("a@b.com", self.code)
        self.pay(user.id, "oid1")
        self.assertEqual(self.left(self.owner_id), 40)
        owner = db.session.get(User, self.owner_id)
        owner.pro_expires_at = None
        db.session.commit()
        _, _, user = self.signup("c@d.com", self.code)
        self.pay(user.id, "oid2")
        self.assertIsNone(db.session.get(User, self.owner_id).pro_expires_at)
        self.assertTrue(db.session.get(User, self.owner_id).is_pro_active)

    def test_yearly_cap_applies_to_referrer_only(self):
        with patch.object(referral, "MAX_REWARDS_PER_YEAR", 1):
            for i in (1, 2):
                _, _, user = self.signup(f"u{i}@b.com", self.code)
                self.pay(user.id, f"oid{i}")
                self.assertEqual(self.left(user.id), 74)
        self.assertEqual(self.left(self.owner_id), 30)

    def test_reward_error_does_not_break_payment(self):
        _, _, user = self.signup("a@b.com", self.code)
        uid = user.id
        with patch.object(referral, "_add_days", side_effect=RuntimeError("x")):
            self.pay(uid, "oid1")
        self.assertEqual(Payment.query.one().status, "success")
        self.assertEqual(self.left(uid), 44)
        self.assertIsNone(Referral.query.one().rewarded_at)        # sonradan yeniden verilebilir

    def test_pages(self):
        self.signup("ayse@b.com", self.code)
        c = self.client()
        token = re.search(r'name="_csrf_token" value="([^"]+)"', c.get("/giris").text).group(1)
        c.post("/giris", data={"_csrf_token": token, "email": "usta@kafe.com", "password": "sifre12345"})
        page = c.get("/panel/davet").text
        self.assertIn(f"/davet/{self.code}", page)
        self.assertIn("Ayşe Y.", page)
        self.assertNotIn("Yılmaz", page)
        self.assertIn("Davet bağlantım", c.get("/panel/abonelik").text)
        self.assertIn("/panel/davet", c.get(f"/davet/{self.code}").headers["Location"])
        self.assertIn("Bunu bir kafeci yaptı", self.client().get("/").text)
        self.assertEqual(self.client().get("/gizlilik-politikasi").status_code, 200)


if __name__ == "__main__":
    unittest.main()
