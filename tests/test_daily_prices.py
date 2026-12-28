"""Günün fiyatları: doğru istek gövdesi, riskli fiyat onayı, sonuç takibi, hesaplar arası sınır."""
import json
import re
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import requests
from cryptography.fernet import Fernet
from flask import g

import daily_prices as dp
from app import create_app
from extensions import db
from integrations import trendyolgo as tgo
from models import Integration, MarketPriceItem, MarketPriceLog, User


class TestConfig:
    TESTING = True
    SECRET_KEY = "test-only"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    RUN_SCHEDULER = False
    TRIAL_DAYS = 14
    ENCRYPTION_KEY = Fernet.generate_key().decode()


def item(barcode, title, price, category=("7", "Sebze"), on=True):
    return {"barcode": barcode, "title": title, "sellingPrice": price, "quantity": 5, "onSale": on,
            "category": {"id": int(category[0]), "name": category[1]}, "images": [{"url": "https://cdn/x.jpg"}]}


class FakeTrendyol:
    """api.tgoapis.com yerine geçer; gelen istekleri saklar."""
    def __init__(self):
        self.items = [item("D1", "Domates", 45), item("M1", "Marul", None, on=False), item("U1", "Muz", 80, ("8", "Meyve"))]
        self.calls, self.fail, self.batch = [], None, {"status": "IN_PROGRESS", "items": []}

    def __call__(self, method, url, **kw):
        self.calls.append((method, url, kw.get("json")))
        r = requests.Response()
        r.status_code = self.fail or 200
        if self.fail:
            r._content = b"{}"
            return r
        if "batch-requests" in url:
            data = self.batch
        elif method == "GET":
            cat = re.search(r"categoryIds=(\d+)", url)
            code = re.search(r"barcode=(\w+)", url)
            rows = [i for i in self.items if (not cat or i["category"]["id"] == int(cat[1])) and (not code or i["barcode"] == code[1])]
            page = int(re.search(r"page=(\d+)", url)[1])
            data = {"content": rows[page * 100:page * 100 + 100], "totalPages": -(-len(rows) // 100), "totalElements": len(rows)}
        else:
            data = {"batchRequestId": "b-1"}
        r.json = lambda: data
        r._content = b"x"
        return r

    def sent(self):
        return [c for c in self.calls if c[0] != "GET"]


class DailyPriceTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig, start_scheduler=False)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.user = self.make("bakkal@x.com")
        self.api = FakeTrendyol()
        patcher = patch.object(tgo.requests, "request", self.api)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def make(self, email):
        u = User(name="Bakkal", email=email)
        u.set_password("sifre12345")
        db.session.add(u)
        db.session.commit()
        return u.id

    def connect(self, user_id=None, store="164", items=(("D1", 7), ("M1", 7), ("U1", 8))):
        intg = Integration(user_id=user_id or self.user, platform="trendyolgo_market", is_active=True,
                           tgo_supplier_id="99", tgo_store_id=store)
        intg.tgo_api_key, intg.tgo_api_secret = "k", "s"
        db.session.add(intg)
        db.session.commit()
        if items:
            dp.save_choice(user_id or self.user, [{"barcode": b, "title": b, "category_id": c} for b, c in items])

    def client(self, user_id=None):
        g.pop("_login_user", None)
        c = self.app.test_client()
        with c.session_transaction() as s:
            s["_user_id"], s["_fresh"], s["_csrf_token"] = str(user_id or self.user), True, "t"
        return c

    def post(self, c, prices, **extra):
        return c.post("/panel/gunluk-fiyatlar/", data={"_csrf_token": "t", "barcode": list(prices),
                                                       "price": list(prices.values()), **extra})

    def test_start_states(self):
        c = self.client()
        self.assertIn("Önce Trendyol Go Market", c.get("/panel/gunluk-fiyatlar/").text)
        self.assertIn(">Günün fiyatları</a>", c.get("/panel/").text)       # Menü yönetimi altında
        self.connect(store="", items=())
        self.assertIn("Şube numarası eksik", c.get("/panel/gunluk-fiyatlar/").text)
        Integration.query.first().tgo_store_id = "164"
        db.session.commit()
        self.assertIn("/urunler", c.get("/panel/gunluk-fiyatlar/").headers["Location"])

    def test_sample_never_calls_trendyol(self):
        c = self.client()
        self.assertIn("Domates (kg)", c.get("/panel/gunluk-fiyatlar/?ornek=1").text)
        self.assertEqual(self.post(c, {"1001": "50"}, ornek="1").status_code, 302)
        self.assertEqual(self.api.calls, [])
        self.assertEqual(MarketPriceLog.query.count(), 0)

    def test_choose_products(self):
        self.connect(items=())
        c = self.client()
        rows = c.get("/panel/gunluk-fiyatlar/tara?page=0").json["rows"]
        self.assertEqual([(p["barcode"], p["category"]) for p in rows], [("D1", "Sebze"), ("M1", "Sebze"), ("U1", "Meyve")])

        def save(items):
            return c.post("/panel/gunluk-fiyatlar/urunler", data={"_csrf_token": "t", "items": json.dumps(items)})
        self.assertIn("en az bir ürün", save([]).text)
        self.assertEqual(save([{"barcode": "U1", "title": "Muz", "category_id": 8}, {"barcode": "U1"}, "kötü", {"barcode": ""}]).status_code, 302)
        page = c.get("/panel/gunluk-fiyatlar/").text
        self.assertIn("Muz", page)
        self.assertNotIn("Domates", page)
        save([{"barcode": "D1", "title": "Domates", "category_id": 7}, {"barcode": "U1", "title": "Muz", "category_id": 8}])
        self.assertEqual([i.barcode for i in dp.chosen(self.user)], ["U1", "D1"])
        self.assertIn('var picked = new Set(["U1", "D1"])', c.get("/panel/gunluk-fiyatlar/urunler").text)
        self.assertEqual(len(dp.parse_choice(json.dumps([{"barcode": str(i)} for i in range(400)]))), dp.MAX_ITEMS)
        self.assertEqual(dp.parse_choice("{bozuk"), [])

    def test_choice_is_private_to_the_account(self):
        self.connect()
        other = self.make("baska@x.com")
        self.connect(other, items=(("U1", 8),))
        self.assertEqual(len(dp.chosen(self.user)), 3)
        self.assertNotIn("Domates", self.client(other).get("/panel/gunluk-fiyatlar/").text)

    def test_large_category_is_read_by_page_and_missing_items_are_reported(self):
        self.api.items = [item(f"S{i}", f"Ürün {i}", 10) for i in range(250)]
        self.connect(items=[(f"S{i}", 7) for i in (1, 5, 120, 130, 240)] + [("SILINDI", 7)])
        page = self.client().get("/panel/gunluk-fiyatlar/").text
        self.assertEqual(page.count('class="dp-row'), 5)
        self.assertIn("1 ürün şu an Trendyol'dan alınamadı: SILINDI", page)
        self.assertLessEqual(len(self.api.calls), 5)

    def test_sample_choice_is_kept_in_the_session(self):
        c = self.client()
        self.assertEqual(len(c.get("/panel/gunluk-fiyatlar/tara?ornek=1").json["rows"]), len(dp.SAMPLE))
        c.post("/panel/gunluk-fiyatlar/urunler", data={"_csrf_token": "t", "ornek": "1", "items": json.dumps([{"barcode": "3004"}])})
        page = c.get("/panel/gunluk-fiyatlar/?ornek=1").text
        self.assertIn("Süt, 1 L", page)
        self.assertNotIn("Domates", page)
        self.assertEqual((self.api.calls, MarketPriceItem.query.count()), ([], 0))

    def test_sends_only_changed_prices(self):
        self.connect()
        r = self.post(self.client(), {"D1": "50,5", "U1": "80", "M1": "", "YOK": "10"})
        self.assertIn("islem=b-1", r.headers["Location"])
        (method, url, body), = self.api.sent()
        self.assertEqual((method, url), ("POST", "https://api.tgoapis.com/integrator/product/grocery/suppliers/99/products/price-and-inventory"))
        self.assertEqual(body, {"items": [{"barcode": "D1", "sellingPrice": 50.5, "storeId": 164}]})
        log = MarketPriceLog.query.one()
        self.assertEqual((log.old_price, log.new_price, log.status), (45, 50.5, "sent"))

    def test_risky_price_needs_confirmation(self):
        self.connect()
        c = self.client()
        page = self.post(c, {"D1": "4,5", "U1": "85"}).text
        self.assertIn("Fiyatlar doğru mu?", page)
        self.assertIn('value="4,50"', page)
        self.assertEqual(self.api.sent(), [])
        self.post(c, {"D1": "4,50", "U1": "85"}, onay="1")
        self.assertEqual(len(self.api.sent()[0][2]["items"]), 2)

    def test_bad_values_send_nothing(self):
        self.connect()
        for bad in ("abc", "0", "-5", "1e9"):
            page = self.post(self.client(), {"D1": bad, "U1": "85"}).text
            self.assertIn("Fiyatı sayı olarak yaz", page)
            self.assertIn('value="85"', page)       # yazılanlar kaybolmaz
        self.assertEqual(self.api.sent(), [])

    def test_closed_product_without_price_can_get_one(self):
        self.connect()
        self.post(self.client(), {"M1": "35"})
        self.assertEqual(self.api.sent()[0][2]["items"][0]["sellingPrice"], 35)

    def test_sent_price_is_shown_until_trendyol_catches_up(self):
        self.connect()
        c = self.client()
        self.post(c, {"D1": "50"})
        self.assertIn("Trendyol işliyor", c.get("/panel/gunluk-fiyatlar/").text)
        self.post(c, {"D1": "50"})                  # aynı gövde 15 dk içinde reddedilir; yeniden gönderilmez
        self.assertEqual(len(self.api.sent()), 1)
        MarketPriceLog.query.one().created_at = datetime.utcnow() - timedelta(hours=2)
        db.session.commit()
        self.assertNotIn("Trendyol işliyor", c.get("/panel/gunluk-fiyatlar/").text)

    def test_result_marks_failed_items(self):
        self.connect()
        c = self.client()
        self.post(c, {"D1": "50", "U1": "85"})
        self.assertFalse(c.get("/panel/gunluk-fiyatlar/sonuc?islem=b-1").json["done"])
        self.api.batch = {"status": "COMPLETED", "failedItemCount": 1, "items": [
            {"requestItem": {"barcode": "D1"}, "status": "SUCCESS", "failureReasons": []},
            {"requestItem": {"barcode": "U1"}, "status": "FAILED", "failureReasons": ["Ürün kilitli"]}]}
        data = c.get("/panel/gunluk-fiyatlar/sonuc?islem=b-1").json
        self.assertEqual((data["done"], data["ok"], data["failed"]), (True, 1, [{"title": "Muz", "reason": "Ürün kilitli"}]))
        self.assertIn("80 TL", c.get("/panel/gunluk-fiyatlar/").text)      # reddedilen fiyat gösterilmez

    def test_other_account_cannot_read_result(self):
        self.connect()
        self.post(self.client(), {"D1": "50"})
        other = self.make("baska@x.com")
        self.connect(other)
        self.assertEqual(self.client(other).get("/panel/gunluk-fiyatlar/sonuc?islem=b-1").status_code, 404)

    def test_open_and_close_product(self):
        self.connect()
        c = self.client()
        r = c.post("/panel/gunluk-fiyatlar/satis", data={"barcode": "D1", "title": "Domates", "on": "0"}, headers={"X-CSRF-Token": "t"})
        self.assertEqual(r.json, {"batch": "b-1"})
        c.post("/panel/gunluk-fiyatlar/satis", data={"barcode": "M1", "title": "Marul", "on": "1"}, headers={"X-CSRF-Token": "t"})
        off, on = self.api.sent()
        self.assertTrue(off[1].endswith("/products/sale-off") and on[1].endswith("/products/sale-on"))
        self.assertEqual(off[2]["items"], [{"barcode": "D1", "storeId": 164, "saleOffReason": "UNSUPPLIED"}])
        self.assertEqual(on[2]["items"], [{"barcode": "M1", "storeId": 164}])
        self.assertIn('data-barcode="D1" aria-pressed="false"', c.get("/panel/gunluk-fiyatlar/").text)

    def test_trendyol_errors_are_explained(self):
        self.connect()
        c = self.client()
        self.api.fail = 401
        self.assertIn("API Key ve Secret", c.get("/panel/gunluk-fiyatlar/").text)
        self.api.fail = 429
        self.assertEqual(c.get("/panel/gunluk-fiyatlar/tara").status_code, 502)
        self.assertEqual(c.post("/panel/gunluk-fiyatlar/satis", data={"barcode": "D1", "on": "0"}, headers={"X-CSRF-Token": "t"}).status_code, 502)
        self.assertEqual(MarketPriceLog.query.count(), 0)

    def test_zero_price_is_refused_by_client(self):
        with self.assertRaises(ValueError):
            tgo.update_grocery_prices("1", "2", "k", "s", {"A": 0})


if __name__ == "__main__":
    unittest.main()
